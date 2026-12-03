# SpecStorm

**SpecStorm** is an automated black-box testing tool for RESTful APIs, submitted to **REST League 2027** (ICSE 2027 Competition Track).

It tests an API using only its OpenAPI/Swagger specification and HTTP. It does not use the API's source code, database or logs, and it does not call any remote LLM.

Authors: Ayush Aggarwal (University of Warwick) and Chintan Patel (Sparkle Security)

Result: **Silver API Tester** badge, 2nd place in all three challenges of REST League 2027.

---

## Approach

SpecStorm targets the three things REST League measures: unique 5XX failures, operation coverage (2XX responses) and code coverage, reached as early as possible in the time budget.

1. **Specification analysis.** SpecStorm parses OpenAPI 3.x and Swagger 2.0 (JSON or YAML). It resolves `$ref` (including recursive schemas), `allOf`, `oneOf` and `anyOf`, as well as path, query, header and cookie parameters, and JSON, form and multipart bodies. The base path comes from `servers` or `basePath`, and the host and port from RESTgym.

2. **Schema- and name-aware input generation.** Values respect type, format (date, date-time, email, uuid, uri…), enum, min/max, length limits, `multipleOf` and simple regular-expression patterns. Examples and defaults from the specification are reused. When the schema says little, field names guide generation, e.g. `email`, `phone`, `page`, `size`, `lat` and `lon`.

3. **Producer/consumer dependency inference via a value pool.** Every scalar in a 2XX response is stored under its normalised field name. It is also stored under resource-qualified keys: an `id` returned by `POST /owners` becomes available as `ownerid`. Path parameters such as `/owners/{ownerId}/pets/{petId}` are then filled with identifiers of resources that really exist. Identifiers removed by a successful `DELETE` are dropped from the pool.

4. **CRUD-ordered warm-up (operation coverage, efficiency).** Operations are first exercised in dependency-friendly order: fewer path parameters first, then POST → PUT → GET → PATCH → DELETE. Each operation is retried with and without optional parameters until it returns a 2XX. This yields most operation coverage within the first seconds, which helps the AUC-based efficiency metrics. Short warm-ups are repeated later for operations that are still uncovered.

5. **Systematic probe round (early fault detection).** Right after the warm-up, every operation receives a fixed set of high-yield faulty requests, spread across operations so that early requests cover the whole API:
   - invalid path values (text, decimals, negative numbers, integer overflow, blanks), also changed all at once for nested paths;
   - wrong or empty query values;
   - a corpus of malformed JSON bodies and wrong content types;
   - every field of a working body replaced by values of the wrong type, missing, or null;
   - duplicate creations;
   - HTTP methods the specification does not declare for a path.

   Related identifiers learned from responses (for example an owner together with one of its pets) are kept as groups and reused together for nested paths such as `/owners/{ownerId}/pets/{petId}`.

6. **Adaptive main loop (fault detection, code coverage).** Several concurrent workers repeatedly pick an operation by weight. The weight favours operations that are still uncovered, operations that recently revealed a new 5XX, and operations tried less often. DELETE operations are down-weighted so that resources persist. For each pick a worker chooses one of three actions:
   - a fresh **nominal** request, giving diverse valid inputs that reach deeper code;
   - a **mutation of a previously successful request** that keeps the valid context but changes one thing. The change may drop a required field or parameter, use a wrong type, a boundary or overflow number, null, an injection-like or very long string, invalid date or email formats, or an unexpected field. Other mutations send malformed JSON or a wrong content type, a non-existent identifier, or a duplicate creation;
   - a **mutation of a fresh request**.

   Each 5XX is grouped by operation, status and a normalised error message, with quoted values, numbers and UUIDs removed. A new group raises the weight of that operation.

The tool runs until RESTgym stops the container. `entrypoint.sh` restarts it if it ever exits.

## Requirements compliance

| Requirement | How SpecStorm meets it |
|---|---|
| Automated | Fully automatic; no human input after start |
| Black-box | Interacts only through HTTP requests derived from the specification |
| REST-specific | Built specifically around OpenAPI operations, REST resource dependencies and CRUD semantics |
| Containerized | `Dockerfile` builds a RESTgym-compliant image |
| Local LLM only | Uses no LLM at all |

## Repository contents

| File | Purpose |
|---|---|
| `specstorm.py` | The tool (Python 3, standard library only; PyYAML is used for YAML specs) |
| `entrypoint.sh` | Container entrypoint; runs SpecStorm indefinitely |
| `Dockerfile` | Builds the RESTgym tool image |
| `restgym-tool-config.yml` | RESTgym enable flag |
| `restgym-tool-manifest.yaml` | RESTgym tool manifest |

## Setup and execution with RESTgym

1. Copy this folder into RESTgym as `tools/specstorm/`, so the Dockerfile is at `tools/specstorm/Dockerfile`.
2. Build the images from the RESTgym root:
   ```
   ./restgym.sh b
   ```
   The image is built with the RESTgym root as build context. To build it manually:
   ```
   docker build -f tools/specstorm/Dockerfile -t restgym-specstorm .
   ```
3. Launch the experiment:
   ```
   ./restgym.sh l
   ```

RESTgym passes the following environment variables, which SpecStorm reads:

| Variable | Meaning |
|---|---|
| `API` | API slug; the spec is read from `/specifications/${API}-openapi.json`, with fallback to `/specifications/${API}.yaml` |
| `HOST`, `PORT` | Where the API (through the RESTgym proxy) is reachable |
| `TIME_BUDGET` | Budget in minutes; used to size the warm-up phase |

Authentication material, when needed, is injected by the RESTgym proxy. For other settings, SpecStorm also accepts these optional variables:

- `AUTH_HEADER` (e.g. `Authorization: Bearer xyz`; separate several headers with `;;`)
- `AUTH_TOKEN`
- `API_KEY`, applied to the `apiKey` security schemes declared in the spec
- `WORKERS` (default 4)
- `SEED`

## Standalone usage

```
python3 specstorm.py --spec path/to/openapi.json --base-url http://localhost:8080 --budget 60 --once
```

`--once` stops at the end of the budget. Without it, the tool runs until it is killed, which is the RESTgym behaviour.

## Validation

- **Specification parsing and generation.** Tested on the JSON and YAML specifications of all RESTgym APIs. This includes the five known REST League 2027 APIs: Kafka REST Proxy, Flight Search, Gestão Hospital, NoteBook Manager and REST PetClinic.
- **Live run on REST PetClinic** (3 minutes, 4 workers):
  - 34/35 operations obtained a 2XX response. The remaining operation, `/oops`, always fails by design.
  - Most coverage was reached within the first second.
  - Numerous distinct 5XX failures were revealed, e.g. conversion errors, constraint violations and concurrent-deletion errors.
- **Container check.** The image was built with the RESTgym root as build context and run with RESTgym's environment variables, host networking and spec mount.

## License

MIT

---

## Citation

If you use SpecStorm, please cite:

```
A. Aggarwal and C. Patel, "SpecStorm: REST League 2027,"
ICSE 2027 Competition Track (under review).
```

## License

MIT, see `LICENSE`.
