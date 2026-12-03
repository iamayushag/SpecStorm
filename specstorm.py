#!/usr/bin/env python3
"""
SpecStorm - an automated black-box testing tool for REST APIs.

SpecStorm reads an OpenAPI 3 / Swagger 2 specification and tests the API only
through HTTP. It combines:
  * schema- and name-aware input generation,
  * a shared value pool harvested from API responses (producer/consumer
    dependency inference, e.g. ids returned by POST /owners reused in
    GET /owners/{ownerId}),
  * a CRUD-ordered warm-up phase that targets operation coverage,
  * an adaptive main loop that mixes nominal requests, mutations of
    previously successful requests and error-inducing fuzzing, with
    operation selection biased towards uncovered operations and towards
    operations that recently revealed new 5XX failures.

No source code, database, logs or remote LLMs are used.

Configuration (environment variables, RESTgym-compatible):
  API          API slug; spec is read from /specifications/$API-openapi.json
               (or /specifications/$API.yaml)
  HOST, PORT   where the API under test is reachable
  TIME_BUDGET  time budget in minutes (optional, default 60)
Optional:
  SPEC         explicit path to the specification
  BASE_URL     explicit base URL (overrides HOST/PORT/servers)
  AUTH_HEADER  raw header to add to every request, e.g. "Authorization: Bearer x"
               (several headers can be separated with ';;')
  AUTH_TOKEN   bearer token
  API_KEY      value for apiKey security schemes declared in the spec
  WORKERS      number of concurrent workers (default 4)
  SEED         random seed (default: random)
"""

import copy
import http.client
import json
import os
import random
import re
import string
import sys
import threading
import time
import urllib.parse
import uuid

try:
    import yaml  # optional, only needed for YAML specifications
except ImportError:  # pragma: no cover
    yaml = None

HTTP_METHODS = ["get", "post", "put", "patch", "delete", "head", "options"]
CRUD_ORDER = {"post": 0, "put": 1, "get": 2, "patch": 3, "head": 4, "options": 5, "delete": 6}


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def singular(word):
    w = norm(word)
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ses") and len(w) > 4:
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


# ---------------------------------------------------------------------------
# Specification loading
# ---------------------------------------------------------------------------

def load_spec(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        return json.loads(text)
    except ValueError:
        if yaml is None:
            raise RuntimeError("YAML specification but PyYAML is not installed")
        return yaml.safe_load(text)


class Resolver:
    def __init__(self, spec):
        self.spec = spec

    def lookup(self, ref):
        if not ref.startswith("#/"):
            return {}
        node = self.spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return {}
        return node

    def resolve(self, node, depth=0, seen=()):
        """Deep-resolve $ref; recursion is cut at a fixed depth."""
        if depth > 8:
            return {"type": "object"}
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                if ref in seen:
                    return {"type": "object"}
                target = self.lookup(ref)
                merged = dict(target) if isinstance(target, dict) else {}
                for k, v in node.items():
                    if k != "$ref":
                        merged[k] = v
                return self.resolve(merged, depth + 1, seen + (ref,))
            return {k: self.resolve(v, depth, seen) for k, v in node.items()}
        if isinstance(node, list):
            return [self.resolve(v, depth, seen) for v in node]
        return node


class Param:
    __slots__ = ("name", "location", "required", "schema")

    def __init__(self, name, location, required, schema):
        self.name, self.location, self.required, self.schema = name, location, required, schema or {}


class Operation:
    def __init__(self, method, path):
        self.method = method
        self.path = path
        self.params = []
        self.body_schema = None
        self.body_type = None
        self.body_required = False
        self.id = f"{method.upper()} {path}"
        # statistics
        self.tries = 0
        self.ok = 0
        self.errors5 = 0
        self.new5 = 0
        self.successes = []  # list of concrete successful requests (dict)
        self.wants_body = False  # the server asked for a body the specification does not declare

    @property
    def collection(self):
        segs = [s for s in self.path.split("/") if s and not s.startswith("{")]
        return norm(segs[-1]) if segs else ""

    def __repr__(self):
        return self.id


def extract_operations(spec):
    r = Resolver(spec)
    ops = []
    swagger2 = "swagger" in spec
    global_consumes = spec.get("consumes", ["application/json"])
    for path, item in (spec.get("paths") or {}).items():
        item = r.resolve(item) if isinstance(item, dict) else {}
        common = item.get("parameters", [])
        for method in HTTP_METHODS:
            if method not in item or not isinstance(item[method], dict):
                continue
            o = item[method]
            op = Operation(method, path)
            params = {}
            for p in list(common) + list(o.get("parameters", [])):
                if not isinstance(p, dict) or "name" not in p:
                    continue
                params[(p["name"], p.get("in"))] = p
            form = {}
            form_req = []
            for (name, loc), p in params.items():
                if swagger2:
                    if loc == "body":
                        op.body_schema = p.get("schema", {})
                        op.body_type = "application/json"
                        op.body_required = p.get("required", False)
                        continue
                    if loc == "formData":
                        sch = {k: v for k, v in p.items() if k not in ("name", "in", "required", "description")}
                        form[name] = sch
                        if p.get("required"):
                            form_req.append(name)
                        continue
                    schema = {k: v for k, v in p.items() if k not in ("name", "in", "required", "description")}
                else:
                    schema = p.get("schema") or {}
                    if "example" in p and "example" not in schema:
                        schema = dict(schema, example=p["example"])
                if loc not in ("path", "query", "header", "cookie"):
                    continue
                if loc == "header" and name.lower() in ("content-type", "accept", "authorization"):
                    continue
                op.params.append(Param(name, loc, bool(p.get("required")) or loc == "path", schema))
            if form:
                op.body_schema = {"type": "object", "properties": form, "required": form_req}
                consumes = o.get("consumes", global_consumes)
                op.body_type = "multipart/form-data" if any("multipart" in c for c in consumes) else "application/x-www-form-urlencoded"
                op.body_required = bool(form_req)
            rb = o.get("requestBody")
            if isinstance(rb, dict):
                content = rb.get("content") or {}
                chosen = None
                for ct in content:
                    if "json" in ct:
                        chosen = ct
                        break
                if chosen is None and content:
                    for pref in ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain"):
                        if pref in content:
                            chosen = pref
                            break
                    if chosen is None:
                        chosen = next(iter(content))
                if chosen is not None:
                    media = content[chosen] or {}
                    op.body_schema = media.get("schema", {}) or {}
                    if "example" in media and "example" not in op.body_schema:
                        op.body_schema = dict(op.body_schema, example=media["example"])
                    op.body_type = chosen
                    op.body_required = bool(rb.get("required", False))
            ops.append(op)
    return ops


def base_url_from_spec(spec, host, port):
    path = ""
    if "swagger" in spec:
        path = spec.get("basePath", "") or ""
    else:
        servers = spec.get("servers") or []
        if servers:
            url = servers[0].get("url", "") or ""
            for var, d in (servers[0].get("variables") or {}).items():
                url = url.replace("{%s}" % var, str(d.get("default", "")))
            path = urllib.parse.urlparse(url).path if "://" in url else url
    path = path.rstrip("/")
    if path and not path.startswith("/"):
        path = "/" + path
    return f"http://{host}:{port}{path}"


# ---------------------------------------------------------------------------
# Value pool: values observed in responses, keyed by normalized field name
# ---------------------------------------------------------------------------

class ValuePool:
    def __init__(self):
        self.by_key = {}
        self.lock = threading.Lock()

    def add(self, key, value):
        if value is None or isinstance(value, (dict, list)):
            return
        if isinstance(value, str) and (len(value) > 200 or not value):
            return
        k = norm(key)
        if not k:
            return
        with self.lock:
            lst = self.by_key.setdefault(k, [])
            if value in lst:
                lst.remove(value)
            lst.append(value)
            if len(lst) > 40:
                del lst[0]

    def harvest(self, data, parent="", collection=""):
        """Recursively store scalar values found in a JSON response."""
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, list) and v and all(not isinstance(x, (dict, list)) for x in v[:5]):
                    # e.g. {"names": ["jvm.memory.used", ...]} -> values for "name"
                    for x in v[:30]:
                        self.add(singular(k), x)
                        self.add(k, x)
                elif isinstance(v, dict) and v and all(isinstance(x, dict) for x in list(v.values())[:5]):
                    # e.g. {"caches": {"airports": {...}}} -> "airports" is a value for "cache"
                    for kk in list(v.keys())[:30]:
                        self.add(singular(k), kk)
                if isinstance(v, (dict, list)):
                    self.harvest(v, k, collection)
                else:
                    self.add(k, v)
                    if parent:
                        self.add(singular(parent) + k, v)
                    if collection and norm(k) == "id":
                        self.add(singular(collection) + "id", v)
                        self.add(collection + "id", v)
        elif isinstance(data, list):
            for v in data[:30]:
                self.harvest(v, parent, collection)

    def get(self, keys):
        with self.lock:
            for k in keys:
                lst = self.by_key.get(norm(k))
                if lst:
                    # prefer recently created values
                    if random.random() < 0.6:
                        return True, lst[-1]
                    return True, random.choice(lst)
        return False, None


# ---------------------------------------------------------------------------
# Input generation
# ---------------------------------------------------------------------------

WORDS = ["alpha", "beta", "gamma", "delta", "test", "sample", "demo", "value", "item", "rest"]


def rand_str(n=8):
    return "".join(random.choice(string.ascii_lowercase) for _ in range(n))


def gen_by_name(name):
    n = norm(name)
    if "email" in n or "mail" == n:
        return f"{rand_str(6)}@example.com"
    if "phone" in n or "telephone" in n or "mobile" in n:
        return "".join(random.choice(string.digits) for _ in range(10))
    if "url" in n or "uri" in n or "website" in n or "link" in n:
        return "http://example.com/" + rand_str(5)
    if "date" in n or n.endswith("at") and len(n) > 4 and n[-4:] in ("edat",):
        return time.strftime("%Y-%m-%d")
    if "password" in n or "pwd" in n:
        return "Passw0rd!" + rand_str(3)
    if n in ("firstname", "lastname", "name", "username", "fullname", "nickname"):
        return random.choice(["John", "Alice", "Maria", "George", "Lucy"]) + rand_str(3)
    if "city" in n:
        return random.choice(["Verona", "Rome", "Dublin", "Paris"])
    if "address" in n or "street" in n:
        return f"{random.randint(1, 200)} Main Street"
    if "country" in n or n in ("lang", "language", "locale"):
        return random.choice(["IT", "IE", "US", "en", "it"])
    if "zip" in n or "postal" in n:
        return str(random.randint(10000, 99999))
    if "currency" in n:
        return random.choice(["EUR", "USD"])
    if "text" in n or "description" in n or "comment" in n or "message" in n or "content" in n:
        return "This is a sample text " + rand_str(4)
    return None


def merge_allof(schema):
    if "allOf" not in schema:
        return schema
    merged = {k: v for k, v in schema.items() if k != "allOf"}
    props = dict(merged.get("properties", {}))
    req = list(merged.get("required", []))
    for sub in schema["allOf"]:
        if not isinstance(sub, dict):
            continue
        sub = merge_allof(sub)
        props.update(sub.get("properties", {}))
        r_ = sub.get("required", []); req += r_ if isinstance(r_, list) else []
        for k, v in sub.items():
            if k not in ("properties", "required") and k not in merged:
                merged[k] = v
    if props:
        merged["properties"] = props
        merged.setdefault("type", "object")
    if req:
        merged["required"] = req
    return merged


def schema_type(schema):
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t:
        return t
    if "properties" in schema or "additionalProperties" in schema:
        return "object"
    if "items" in schema:
        return "array"
    return "string"


class Generator:
    def __init__(self, pool):
        self.pool = pool

    def from_pool(self, name, op=None, location=None):
        keys = [name]
        n = norm(name)
        if op is not None and location == "path":
            # /owners/{ownerId} or /owners/{id}: look for the collection's ids
            segs = op.path.split("/")
            for i, s in enumerate(segs):
                if s.strip("{}") == name and s.startswith("{") and i > 0:
                    prev = segs[i - 1]
                    if prev and not prev.startswith("{"):
                        keys = [singular(prev) + "id", norm(prev) + "id", name] + keys
                    break
        if n.endswith("id") and n != "id":
            keys.append(n[:-2] + "id")
            keys.append(n[:-2])
        if n in ("id",) and op is not None:
            keys.append(singular(op.collection) + "id")
        words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", str(name))
        if len(words) > 1:
            # requiredMetricName -> metricname, name
            keys.append("".join(words[-2:]))
            keys.append(words[-1])
        return self.pool.get(keys)

    def value(self, schema, name="", op=None, location=None, depth=0, use_pool=True):
        schema = merge_allof(schema or {})
        if depth > 6:
            return None
        for key in ("oneOf", "anyOf"):
            if key in schema and schema[key]:
                choices = [s for s in schema[key] if isinstance(s, dict)]
                if choices:
                    base = {k: v for k, v in schema.items() if k != key}
                    sub = dict(base)
                    sub.update(merge_allof(random.choice(choices)))
                    return self.value(sub, name, op, location, depth + 1, use_pool)
        t = schema_type(schema)
        if "enum" in schema and schema["enum"]:
            return random.choice(schema["enum"])
        if use_pool and t not in ("object", "array") and name:
            found, v = self.from_pool(name, op, location)
            if found and random.random() < 0.85:
                return self.coerce(v, t)
        r = random.random()
        if "example" in schema and r < 0.5 and not isinstance(schema["example"], (dict, list)):
            return schema["example"]
        if "x-example" in schema and r < 0.5:
            return schema["x-example"]
        if "default" in schema and r < 0.25 and schema["default"] is not None:
            return schema["default"]
        if t == "object":
            return self.obj(schema, op, depth, use_pool)
        if t == "array":
            items = schema.get("items", {}) or {}
            mn = schema.get("minItems", 1)
            mx = max(mn, min(schema.get("maxItems", 3), 3))
            count = random.randint(max(mn, 1 if mn else 0), max(mx, 1))
            vals = [self.value(items, singular(name), op, None, depth + 1, use_pool) for _ in range(count)]
            if schema.get("uniqueItems"):
                uniq = []
                for v in vals:
                    if v not in uniq:
                        uniq.append(v)
                vals = uniq
            return vals
        if t in ("integer", "number"):
            return self.num(schema, t, name)
        if t == "boolean":
            return random.choice([True, False])
        return self.string(schema, name)

    @staticmethod
    def coerce(v, t):
        try:
            if t == "integer":
                return int(v)
            if t == "number":
                return float(v) if not isinstance(v, (int, float)) else v
            if t == "string":
                return v if isinstance(v, str) else str(v).lower() if isinstance(v, bool) else str(v)
            if t == "boolean":
                return v if isinstance(v, bool) else str(v).lower() == "true"
        except (TypeError, ValueError):
            pass
        return v

    def num(self, schema, t, name):
        mn = schema.get("minimum")
        mx = schema.get("maximum")
        if schema.get("exclusiveMinimum") is True and mn is not None:
            mn += 1
        elif isinstance(schema.get("exclusiveMinimum"), (int, float)) and not isinstance(schema.get("exclusiveMinimum"), bool):
            mn = schema["exclusiveMinimum"] + 1
        if schema.get("exclusiveMaximum") is True and mx is not None:
            mx -= 1
        elif isinstance(schema.get("exclusiveMaximum"), (int, float)) and not isinstance(schema.get("exclusiveMaximum"), bool):
            mx = schema["exclusiveMaximum"] - 1
        n = norm(name)
        if mn is None and mx is None:
            if any(k in n for k in ("page", "offset", "skip")):
                mn, mx = 0, 3
            elif any(k in n for k in ("size", "limit", "count", "per")):
                mn, mx = 1, 20
            elif "year" in n:
                mn, mx = 1990, 2026
            elif "age" in n:
                mn, mx = 18, 80
            elif "lat" in n:
                mn, mx = -80, 80
            elif "lon" in n or "lng" in n:
                mn, mx = -170, 170
            else:
                mn, mx = 1, 100
        elif mn is None:
            mn = min(0, mx)
        elif mx is None:
            mx = mn + 100
        if mx < mn:
            mx = mn
        if t == "integer":
            v = random.randint(int(mn), int(mx))
            mult = schema.get("multipleOf")
            if isinstance(mult, int) and mult > 0:
                v = (v // mult) * mult
            return v
        return round(random.uniform(float(mn), float(mx)), 2)

    def string(self, schema, name):
        fmt = schema.get("format", "")
        if fmt == "date":
            return f"{random.randint(2000, 2025)}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}"
        if fmt == "date-time":
            d = f"{random.randint(2000, 2025)}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}"
            r = random.random()
            if r < 0.55:
                return f"{d}T10:{random.randint(10, 59)}:00Z"
            if r < 0.8:
                return f"{d}T10:{random.randint(10, 59)}:00"
            return d
        if fmt == "time":
            return f"{random.randint(0, 23):02d}:{random.randint(0, 59):02d}:00"
        if fmt == "email":
            return f"{rand_str(6)}@example.com"
        if fmt == "uuid":
            return str(uuid.uuid4())
        if fmt in ("uri", "url"):
            return "http://example.com/" + rand_str(5)
        if fmt in ("ipv4",):
            return f"192.168.{random.randint(0, 255)}.{random.randint(1, 254)}"
        if fmt in ("byte",):
            return "aGVsbG8="
        if fmt in ("binary",):
            return rand_str(16)
        if fmt == "password":
            return "Passw0rd!" + rand_str(3)
        pattern = schema.get("pattern")
        if pattern:
            v = gen_from_pattern(pattern)
            if v is not None:
                return v
        v = gen_by_name(name)
        mn = schema.get("minLength", 0) or 0
        mx = schema.get("maxLength")
        if v is None:
            v = random.choice(WORDS) + rand_str(4)
        if len(v) < mn:
            v = v + rand_str(mn - len(v))
        if mx is not None and len(v) > mx:
            v = v[:max(mx, 0)]
        return v

    def obj(self, schema, op, depth, use_pool, full=None):
        props = schema.get("properties", {}) or {}
        req = schema.get("required", [])
        req = set(x for x in req if isinstance(x, str)) if isinstance(req, list) else set()
        out = {}
        if full is None:
            full = random.random() < 0.7
        for pname, psch in props.items():
            if not isinstance(psch, dict):
                continue
            if psch.get("readOnly") and pname not in req:
                continue
            if pname in req or full or random.random() < 0.5:
                out[pname] = self.value(psch, pname, op, None, depth + 1, use_pool)
        ap = schema.get("additionalProperties")
        if not props and isinstance(ap, dict):
            out[rand_str(5)] = self.value(ap, "", op, None, depth + 1, use_pool)
        return out


def gen_from_pattern(pattern):
    """Very small generator for simple regular expressions."""
    p = pattern.strip("^$")
    out = []
    i = 0
    try:
        while i < len(p):
            c = p[i]
            if c == "[":
                j = p.index("]", i)
                cls = p[i + 1:j]
                chars = []
                k = 0
                while k < len(cls):
                    if k + 2 < len(cls) and cls[k + 1] == "-":
                        chars += [chr(x) for x in range(ord(cls[k]), ord(cls[k + 2]) + 1)]
                        k += 3
                    else:
                        if cls[k] != "\\":
                            chars.append(cls[k])
                        k += 1
                atom = lambda chars=chars: random.choice(chars or ["a"])
                i = j + 1
            elif c == "\\" and i + 1 < len(p):
                d = p[i + 1]
                if d == "d":
                    atom = lambda: random.choice(string.digits)
                elif d == "w":
                    atom = lambda: random.choice(string.ascii_letters)
                elif d == "s":
                    atom = lambda: " "
                else:
                    atom = lambda d=d: d
                i += 2
            elif c in "()|":
                return None
            elif c == ".":
                atom = lambda: random.choice(string.ascii_lowercase)
                i += 1
            else:
                atom = lambda c=c: c
                i += 1
            reps = 1
            if i < len(p) and p[i] in "*+?{":
                if p[i] == "*":
                    reps = random.randint(0, 3)
                    i += 1
                elif p[i] == "+":
                    reps = random.randint(1, 4)
                    i += 1
                elif p[i] == "?":
                    reps = random.randint(0, 1)
                    i += 1
                else:
                    j = p.index("}", i)
                    rng = p[i + 1:j].split(",")
                    lo = int(rng[0] or 0)
                    hi = int(rng[1]) if len(rng) > 1 and rng[1] else (lo if len(rng) == 1 else lo + 3)
                    reps = random.randint(lo, hi)
                    i = j + 1
            out.extend(atom() for _ in range(reps))
        s = "".join(out)
        return s if re.fullmatch(pattern.strip("^$"), s) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Mutation operators (aimed at 5XX failures)
# ---------------------------------------------------------------------------

NASTY_STRINGS = [
    "", " ", "null", "undefined", "-1", "0", "NaN", "9" * 30, "1e400", "a" * 5000,
    "'", "\"", "' OR '1'='1", "\\", "%", "%00", "../../etc/passwd", "<script>", "{}", "[]",
    "\u0000", "ü€漢字😀", "2020-13-45", "abc@", "true", "${7*7}",
]
RAW_BODIES = [
    "", " ", "{", "}", "[", "{\"a\":", "{\"a\":1,}", "{'a': 1}", "nul", "tru", "(", "$", "#",
    "not json", "{\"a\" 1}", "[1,2", "\"\"", "null", "{} {}", "\u0000", "{\"a\":\"\u0000\"}",
    "/* c */ {}", "{\"a\":NaN}", "{\"a\":1e999}", "{\"a\":-}", "{\"a\":01}", "[" * 300, "{" * 300,
    "\ufeff{}", "{\"a\":\"\\x\"}",
]
NASTY_NUMBERS = [0, -1, -999999, 2147483647, 2147483648, -2147483649, 9223372036854775807,
                 9223372036854775808, 1.5, -0.0001, 1e308, 10 ** 20]


def normalize_error(msg):
    """Collapse input-specific parts of an error message (values, ids, numbers)."""
    m = re.sub(r"(['\"`]).*?\1", "Q", msg)
    m = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}", "U", m)
    m = re.sub(r"\d+(\.\d+)?", "N", m)
    m = re.sub(r"\s+", " ", m)
    return m[:90]


def nasty_value():
    r = random.random()
    if r < 0.45:
        return random.choice(NASTY_STRINGS)
    if r < 0.85:
        return random.choice(NASTY_NUMBERS)
    return random.choice([None, True, [], {}, [None], {"a": None}])


def mutate_body(body, schema):
    """Return a mutated copy of a JSON body."""
    b = copy.deepcopy(body)
    if not isinstance(b, dict) or not b:
        return random.choice([nasty_value(), {}, [], None, [b]])
    keys = list(b.keys())
    choice = random.random()
    k = random.choice(keys)
    if choice < 0.25:
        del b[k]                         # drop (possibly required) field
    elif choice < 0.55:
        b[k] = nasty_value()             # wrong type / boundary
    elif choice < 0.65:
        b[k] = None                      # explicit null
    elif choice < 0.75:
        for kk in keys:                  # null everything
            b[kk] = None
    elif choice < 0.85:
        b[rand_str(6)] = nasty_value()   # unexpected field
    else:
        sub = b[k]
        if isinstance(sub, dict) and sub:
            b[k] = mutate_body(sub, {})
        elif isinstance(sub, list) and sub:
            b[k] = [mutate_body(sub[0], {}) if isinstance(sub[0], dict) else nasty_value()]
        else:
            b[k] = nasty_value()
    return b


# ---------------------------------------------------------------------------
# The tester
# ---------------------------------------------------------------------------

class Tester:
    def __init__(self, spec, base_url, budget_s, workers=4):
        self.spec = spec
        self.ops = extract_operations(spec)
        self.base = urllib.parse.urlparse(base_url)
        self.base_path = self.base.path.rstrip("/")
        self.pool = ValuePool()
        self.gen = Generator(self.pool)
        self.budget = budget_s
        self.start = time.time()
        self.workers = workers
        self.lock = threading.Lock()
        self.faults = set()
        self.total = 0
        self.bindings = []  # groups of related identifiers, e.g. {ownerid: 3, petid: 7}
        self.headers = self.auth_headers()
        self.harvest_spec_examples()
        log(f"SpecStorm: {len(self.ops)} operations, base {base_url}, budget {budget_s // 60} min")

    # -- auth ---------------------------------------------------------------
    def auth_headers(self):
        h = {}
        raw = os.environ.get("AUTH_HEADER", "")
        for part in raw.split(";;"):
            if ":" in part:
                k, v = part.split(":", 1)
                h[k.strip()] = v.strip()
        tok = os.environ.get("AUTH_TOKEN")
        if tok and "Authorization" not in h:
            h["Authorization"] = tok if tok.lower().startswith(("bearer ", "basic ")) else "Bearer " + tok
        key = os.environ.get("API_KEY")
        self.api_key_query = {}
        if key:
            schemes = (self.spec.get("components", {}) or {}).get("securitySchemes") or self.spec.get("securityDefinitions") or {}
            for s in schemes.values():
                if isinstance(s, dict) and s.get("type") == "apiKey":
                    if s.get("in") == "header":
                        h[s.get("name", "X-API-Key")] = key
                    elif s.get("in") == "query":
                        self.api_key_query[s.get("name", "api_key")] = key
            if not schemes:
                h["X-API-Key"] = key
        return h

    def harvest_spec_examples(self):
        def walk(node, parent=""):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k == "example":
                        if isinstance(v, (dict, list)):
                            self.pool.harvest(v, parent)
                    elif k == "properties" and isinstance(v, dict):
                        for pn, ps in v.items():
                            if isinstance(ps, dict) and "example" in ps and not isinstance(ps["example"], (dict, list)):
                                self.pool.add(pn, ps["example"])
                            walk(ps, pn)
                    else:
                        walk(v, k)
            elif isinstance(node, list):
                for v in node:
                    walk(v, parent)
        try:
            walk(self.spec)
        except RecursionError:
            pass

    # -- HTTP ---------------------------------------------------------------
    def conn(self):
        port = self.base.port or 80
        return http.client.HTTPConnection(self.base.hostname, port, timeout=15)

    def send(self, conn_holder, op, req):
        path = op.path
        for name, v in req["path"].items():
            sv = v if isinstance(v, str) else json.dumps(v) if isinstance(v, (dict, list)) else str(v).lower() if isinstance(v, bool) else str(v)
            path = path.replace("{%s}" % name, urllib.parse.quote(sv, safe=""))
        query = dict(self.api_key_query)
        query_pairs = []
        for name, v in req["query"].items():
            if isinstance(v, list):
                for x in v:
                    query_pairs.append((name, str(x).lower() if isinstance(x, bool) else str(x)))
            elif isinstance(v, dict):
                query_pairs.append((name, json.dumps(v)))
            elif v is None:
                query_pairs.append((name, ""))
            else:
                query_pairs.append((name, str(v).lower() if isinstance(v, bool) else str(v)))
        query_pairs += list(query.items())
        url = self.base_path + path
        if query_pairs:
            url += "?" + urllib.parse.urlencode(query_pairs)
        headers = {"Accept": "application/json, */*"}
        headers.update(self.headers)
        for name, v in req["header"].items():
            headers[name] = str(v)[:500].replace("\r", "").replace("\n", "")
        if req["cookie"]:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in req["cookie"].items())
        data = None
        if req.get("raw_body") is not None:
            data = req["raw_body"].encode("utf-8", "replace")
            headers["Content-Type"] = req.get("content_type") or "application/json"
        elif "body" in req:
            ct = req.get("content_type") or "application/json"
            b = req["body"]
            if "json" in ct:
                data = json.dumps(b).encode()
            elif "x-www-form-urlencoded" in ct and isinstance(b, dict):
                data = urllib.parse.urlencode({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in b.items()}).encode()
            elif "multipart" in ct and isinstance(b, dict):
                boundary = "----specstorm" + rand_str(10)
                parts = []
                for k, v in b.items():
                    val = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{val}\r\n")
                parts.append(f"--{boundary}--\r\n")
                data = "".join(parts).encode("utf-8", "replace")
                ct = f"multipart/form-data; boundary={boundary}"
            else:
                data = (b if isinstance(b, str) else json.dumps(b)).encode("utf-8", "replace")
            headers["Content-Type"] = ct
        try:
            url.encode("ascii")
        except UnicodeEncodeError:
            url = urllib.parse.quote(url, safe="/?&=%")
        for attempt in range(2):
            try:
                if conn_holder[0] is None:
                    conn_holder[0] = self.conn()
                c = conn_holder[0]
                c.request(op.method.upper(), url, body=data, headers=headers)
                resp = c.getresponse()
                body = resp.read()
                if resp.getheader("Connection", "").lower() == "close":
                    c.close()
                    conn_holder[0] = None
                return resp.status, body
            except Exception:
                try:
                    if conn_holder[0]:
                        conn_holder[0].close()
                except Exception:
                    pass
                conn_holder[0] = None
                time.sleep(0.2)
        return None, b""

    # -- request construction ----------------------------------------------
    def build(self, op, include_optional=None):
        req = {"path": {}, "query": {}, "header": {}, "cookie": {}}
        if include_optional is None:
            include_optional = random.random()
        for p in op.params:
            if p.required or random.random() < include_optional:
                req[p.location][p.name] = self.gen.value(p.schema, p.name, op, p.location)
        if random.random() < 0.8:
            self.apply_binding(op, req)
        if op.body_schema is None and (op.wants_body or random.random() < 0.15):
            objs = [p for p in op.params if p.location == "query" and schema_type(merge_allof(p.schema)) == "object"]
            if objs:
                p = objs[0]
                req["query"].pop(p.name, None)
                req["body"] = self.gen.value(p.schema, p.name, op, None)
                req["content_type"] = "application/json"
        if op.body_schema is not None and (op.body_required or op.method in ("post", "put", "patch") or random.random() < 0.5):
            schema = op.body_schema
            if "example" in schema and isinstance(schema["example"], (dict, list)) and random.random() < 0.3:
                req["body"] = copy.deepcopy(schema["example"])
            else:
                req["body"] = self.gen.value(schema, singular(op.collection), op, None)
            req["content_type"] = op.body_type
        return req

    def mutate(self, op, base):
        req = copy.deepcopy(base)
        ops = []
        if op.params:
            ops += ["param"] * 3 + ["drop"]
        if "body" in req:
            ops += ["body"] * 4 + ["raw", "raw", "ctype"]
        ops += ["nonexist", "dup"] if op.method == "post" else ["nonexist"]
        if sum(1 for p in op.params if p.location == "path") > 1:
            ops += ["allpath"]
        kind = random.choice(ops)
        if kind == "param":
            p = random.choice(op.params)
            req[p.location][p.name] = nasty_value() if p.location != "path" else random.choice(NASTY_STRINGS[:20] + NASTY_NUMBERS)
            if p.location == "path" and req[p.location][p.name] in ("", None):
                req[p.location][p.name] = "0"
        elif kind == "drop":
            p = random.choice(op.params)
            if p.location != "path":
                req[p.location].pop(p.name, None)
            else:
                req["path"][p.name] = " "
        elif kind == "body":
            for _ in range(random.randint(1, 2)):
                req["body"] = mutate_body(req["body"], op.body_schema)
        elif kind == "raw":
            req["raw_body"] = random.choice(RAW_BODIES)
            if random.random() < 0.2:
                req["content_type"] = random.choice(["text/plain", "application/xml", "application/json"])
        elif kind == "ctype":
            req["raw_body"] = json.dumps(req["body"])
            req["content_type"] = random.choice(["multipart/form-data", "application/xml", "text/plain",
                                                 "application/x-www-form-urlencoded", "application/octet-stream"])
        elif kind == "allpath":
            v = random.choice([-1, "abc", 0, 2147483648, "1.5"])
            for p in op.params:
                if p.location == "path":
                    req["path"][p.name] = v
        elif kind == "nonexist":
            path_ps = [p for p in op.params if p.location == "path"]
            if path_ps:
                p = random.choice(path_ps)
                req["path"][p.name] = random.choice([999999999, 0, -1, str(uuid.uuid4()), "abc"])
            elif op.params:
                p = random.choice(op.params)
                req[p.location][p.name] = random.choice([999999999, -1, "zzzz"])
        # "dup": resend unchanged (duplicate creation often triggers constraint errors)
        return req

    # -- bookkeeping -------------------------------------------------------
    def record(self, op, req, status, body):
        with self.lock:
            self.total += 1
            op.tries += 1
        if status is None:
            return
        parsed = None
        if body:
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = None
        if 200 <= status < 300:
            with self.lock:
                op.ok += 1
                if len(op.successes) < 25:
                    op.successes.append(req)
                elif random.random() < 0.2:
                    op.successes[random.randrange(25)] = req
            if parsed is not None:
                self.pool.harvest(parsed, "", op.collection)
            try:
                self.learn_bindings(op, req, parsed)
            except Exception:
                pass
            # values we sent successfully are valid values too
            if op.method in ("post", "put", "patch"):
                if isinstance(req.get("body"), dict):
                    self.pool.harvest(req["body"], "", "")
                for loc in ("path", "query"):
                    for k, v in req[loc].items():
                        self.pool.add(k, v)
            if op.method == "delete":
                # remove deleted identifiers from the pool
                for k, v in req["path"].items():
                    for key in list(self.pool.by_key):
                        with self.pool.lock:
                            lst = self.pool.by_key.get(key)
                            if lst and v in lst and ("id" in key or key == norm(k)):
                                lst.remove(v)
        elif status >= 500:
            msg = body[:300].decode("utf-8", "replace")
            if isinstance(parsed, dict):
                msg = str(parsed.get("message") or parsed.get("error") or parsed.get("detail") or parsed.get("title") or msg)
            msg = normalize_error(msg)
            sig = (op.id, status, msg)
            with self.lock:
                op.errors5 += 1
                if sig not in self.faults:
                    self.faults.add(sig)
                    op.new5 += 1
                    log(f"new 5XX #{len(self.faults)}: {op.id} -> {status}")
        elif 400 <= status < 500 and op.body_schema is None and not op.wants_body:
            if b"body is missing" in body[:400] or b"request body" in body[:400].lower():
                op.wants_body = True

    def elapsed(self):
        return time.time() - self.start

    # -- phases -------------------------------------------------------------
    def warmup(self, conn_holder, deadline, only_uncovered=False):
        """CRUD-ordered passes trying to obtain a 2XX for every operation."""
        order = sorted(self.ops, key=lambda o: (o.path.count("{"), CRUD_ORDER.get(o.method, 9), o.path))
        delete_ops = [o for o in order if o.method == "delete"]
        order = [o for o in order if o.method != "delete"] + delete_ops
        for rnd in range(3):
            for op in order:
                if time.time() > deadline:
                    return
                if op.ok and (rnd > 0 or only_uncovered):
                    continue
                attempts = 4 if rnd == 0 else 6
                for a in range(attempts):
                    try:
                        req = self.build(op, include_optional=0.0 if a % 2 == 0 else 0.7)
                        st, body = self.send(conn_holder, op, req)
                        self.record(op, req, st, body)
                    except Exception as e:
                        log(f"internal error on {op.id}: {e!r}")
                        break
                    if st is not None and 200 <= st < 300:
                        break

    # -- related identifiers ----------------------------------------------
    def add_binding(self, b):
        if len(b) < 2:
            return
        with self.lock:
            if b in self.bindings:
                return
            self.bindings.append(b)
            if len(self.bindings) > 300:
                del self.bindings[0]

    def learn_bindings(self, op, req, parsed):
        ctx = {}
        segs = op.path.split("/")
        for i, sgm in enumerate(segs):
            if sgm.startswith("{"):
                name = sgm.strip("{}")
                if name in req["path"]:
                    v = req["path"][name]
                    ctx[norm(name)] = v
                    if i > 0 and not segs[i - 1].startswith("{"):
                        ctx[singular(segs[i - 1]) + "id"] = v

        def walk(obj, key, c, depth):
            if depth > 3:
                return
            if isinstance(obj, list):
                for x in obj[:20]:
                    walk(x, key, c, depth + 1)
            elif isinstance(obj, dict):
                c2 = dict(c)
                if "id" in obj and not isinstance(obj["id"], (dict, list)):
                    c2[singular(key) + "id"] = obj["id"]
                    self.add_binding(c2)
                for k, v in obj.items():
                    if isinstance(v, (dict, list)):
                        walk(v, k, c2, depth + 1)

        if parsed is not None:
            walk(parsed, op.collection, ctx, 0)
        else:
            self.add_binding(ctx)

    def apply_binding(self, op, req):
        names = [p.name for p in op.params if p.location == "path"]
        if len(names) < 2 or not self.bindings:
            return
        segs = op.path.split("/")
        keys = {}
        for i, sgm in enumerate(segs):
            if sgm.startswith("{"):
                n = sgm.strip("{}")
                cand = [norm(n)]
                if i > 0 and not segs[i - 1].startswith("{"):
                    cand.append(singular(segs[i - 1]) + "id")
                keys[n] = cand
        with self.lock:
            sample = random.sample(self.bindings, min(60, len(self.bindings)))
        best, score = None, 0
        for b in sample:
            sc = sum(1 for n in names if any(k in b for k in keys.get(n, [])))
            if sc > score:
                best, score = b, sc
        if best is None or score < 2:
            return
        for n in names:
            for k in keys.get(n, []):
                if k in best:
                    req["path"][n] = best[k]
                    break

    # -- systematic probes -------------------------------------------------
    def probes_for(self, op):
        """Deterministic, high-yield fault probes for one operation."""
        out = []
        base = copy.deepcopy(op.successes[0]) if op.successes else self.build(op, include_optional=0.0)

        def variant(**changes):
            r = copy.deepcopy(base)
            for k, v in changes.items():
                r[k] = v
            return r

        path_ps = [p for p in op.params if p.location == "path"]
        for p in path_ps:
            for v in ("abc", "1.5", -1, 2147483648, " ", 0, 999999999):
                r = copy.deepcopy(base)
                r["path"][p.name] = v
                out.append(r)
        if len(path_ps) > 1:
            for v in (-1, "abc"):
                r = copy.deepcopy(base)
                for p in path_ps:
                    r["path"][p.name] = v
                out.append(r)
        for p in [p for p in op.params if p.location in ("query", "header")][:5]:
            for v in ("abc", -1, "", 2147483648):
                r = copy.deepcopy(base)
                r[p.location][p.name] = v
                out.append(r)
            if p.name in base[p.location]:
                r = copy.deepcopy(base)
                r[p.location].pop(p.name, None)
                out.append(r)
        if op.body_schema is not None:
            ct = op.body_type or "application/json"
            for raw in RAW_BODIES:
                out.append(variant(raw_body=raw, content_type=ct))
            body = base.get("body")
            text = json.dumps(body) if body is not None else "{}"
            for other in ("multipart/form-data", "application/xml", "text/plain", "application/octet-stream",
                          "application/x-www-form-urlencoded"):
                if other != ct:
                    out.append(variant(raw_body=text, content_type=other))
            r = copy.deepcopy(base)
            r.pop("body", None)
            out.append(r)
            if isinstance(body, dict):
                for key in list(body.keys())[:10]:
                    orig = body[key]
                    if isinstance(orig, bool):
                        vals = ["abc", 5, None]
                    elif isinstance(orig, (int, float)):
                        vals = ["abc", 10 ** 20, 1.5, {}, -1, None]
                    elif isinstance(orig, str):
                        vals = [{}, [], 123, "", "a" * 300, "2020-13-45", None]
                    elif isinstance(orig, list):
                        vals = ["abc", {}, [None], [{}], [], None]
                    elif isinstance(orig, dict):
                        vals = ["abc", [], {}, None, mutate_body(orig, {})]
                    else:
                        vals = ["abc", {}, 1]
                    for v in vals:
                        b = copy.deepcopy(body)
                        b[key] = v
                        out.append(variant(body=b))
                    b = copy.deepcopy(body)
                    b.pop(key, None)
                    out.append(variant(body=b))
                out.append(variant(body={}))
                out.append(variant(body=[body]))
                out.append(variant(body={k: None for k in body}))
        if op.method == "post":
            out.append(copy.deepcopy(base))
            out.append(copy.deepcopy(base))
        return out

    def probe_phase(self, deadline):
        # operations declared in the specification and methods the paths do not declare
        jobs = []
        per_op = [(op, self.probes_for(op)) for op in sorted(self.ops, key=lambda o: o.method == "delete")]
        declared = {}
        for op in self.ops:
            declared.setdefault(op.path, []).append(op)
        for path, plist in declared.items():
            have = {o.method for o in plist}
            tmpl = plist[0]
            for m in ("get", "post", "put", "delete", "patch"):
                if m not in have:
                    fake = Operation(m, path)
                    fake.params = tmpl.params
                    fake.body_schema, fake.body_type = tmpl.body_schema, tmpl.body_type
                    base = copy.deepcopy(tmpl.successes[0]) if tmpl.successes else self.build(tmpl, 0.0)
                    per_op.append((fake, [base]))
        # round robin across operations so that early requests are spread out
        i = 0
        while any(i < len(lst) for _, lst in per_op):
            for op, lst in per_op:
                if i < len(lst):
                    jobs.append((op, lst[i]))
            i += 1
        lock = threading.Lock()
        it = iter(jobs)

        def run_jobs():
            conn_holder = [None]
            while time.time() < deadline:
                with lock:
                    job = next(it, None)
                if job is None:
                    return
                op, req = job
                try:
                    st, body = self.send(conn_holder, op, req)
                    self.record(op, req, st, body)
                except Exception as e:
                    log(f"internal error in probe: {e!r}")

        threads = [threading.Thread(target=run_jobs, daemon=True) for _ in range(self.workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        log(f"probe phase done: {len(jobs)} probes")

    def pick_op(self):
        weights = []
        for o in self.ops:
            w = 1.0
            if o.ok == 0:
                w += 3.0 / (1 + o.tries / 30)        # uncovered: keep trying, with decay
            w += 4.0 * o.new5 / (1 + o.errors5 / 10)  # productive in 5XX
            w += 1.0 / (1 + o.tries / 50)             # novelty
            if o.method == "delete":
                w *= 0.4
            weights.append(w)
        return random.choices(self.ops, weights=weights)[0]

    def worker(self, wid, deadline):
        conn_holder = [None]
        random.seed((os.getpid() * 1000 + wid) ^ int(time.time()))
        while time.time() < deadline:
            try:
                op = self.pick_op()
                r = random.random()
                if op.successes and r < 0.45:
                    req = self.mutate(op, random.choice(op.successes))
                elif r < 0.75:
                    req = self.build(op)
                else:
                    req = self.mutate(op, self.build(op))
                st, body = self.send(conn_holder, op, req)
                self.record(op, req, st, body)
            except Exception as e:
                log(f"internal error: {e!r}")
                time.sleep(0.05)

    def report(self):
        covered = sum(1 for o in self.ops if o.ok)
        log(f"requests={self.total} ops_2xx={covered}/{len(self.ops)} unique_5xx={len(self.faults)} elapsed={int(self.elapsed())}s")

    def run(self, forever=True):
        if not self.ops:
            log("No operations found in the specification.")
            return
        warm_deadline = self.start + max(60, self.budget * 0.15)
        self.warmup([None], warm_deadline)
        self.report()
        self.probe_phase(time.time() + max(60, self.budget * 0.2))
        self.warmup([None], time.time() + 20, only_uncovered=True)
        self.report()
        epoch = 0
        while True:
            epoch += 1
            # work in 2-minute epochs so that progress is logged regularly
            deadline = time.time() + 120
            end = self.start + self.budget
            if not forever and time.time() >= end:
                break
            if not forever:
                deadline = min(deadline, end)
            threads = [threading.Thread(target=self.worker, args=(i, deadline), daemon=True) for i in range(self.workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.report()
            # every few epochs, re-run a short warm-up for still-uncovered operations
            if epoch % 3 == 0:
                self.warmup([None], time.time() + 30, only_uncovered=True)


def find_spec():
    if os.environ.get("SPEC"):
        return os.environ["SPEC"]
    api = os.environ.get("API", "")
    candidates = []
    if api:
        candidates += [f"/specifications/{api}-openapi.json", f"/specifications/{api}.yaml",
                       f"/specifications/{api}.yml", f"/specifications/{api}.json"]
    if os.path.isdir("/specifications"):
        files = sorted(os.listdir("/specifications"))
        if len(files) <= 2:
            candidates += [os.path.join("/specifications", f) for f in files]
    for c in candidates:
        if os.path.isfile(c):
            return c
    raise SystemExit(f"Specification not found (API={api!r}); set SPEC or API")


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="SpecStorm black-box REST API tester")
    ap.add_argument("--spec", default=None)
    ap.add_argument("--base-url", default=os.environ.get("BASE_URL"))
    ap.add_argument("--budget", type=float, default=float(os.environ.get("TIME_BUDGET", "60")), help="minutes")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("WORKERS", "4")))
    ap.add_argument("--once", action="store_true", help="stop at the end of the budget instead of running forever")
    args = ap.parse_args(argv)
    if os.environ.get("SEED"):
        random.seed(int(os.environ["SEED"]))
    spec_path = args.spec or find_spec()
    spec = load_spec(spec_path)
    base = args.base_url or base_url_from_spec(spec, os.environ.get("HOST", "localhost"), os.environ.get("PORT", "9090"))
    sys.setrecursionlimit(10000)
    t = Tester(spec, base, int(args.budget * 60), args.workers)
    t.run(forever=not args.once)


if __name__ == "__main__":
    main(sys.argv[1:])
