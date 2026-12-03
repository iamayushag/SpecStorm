# SpecStorm - RESTgym tool image.
# Build context is the RESTgym root directory (as done by `./restgym.sh b`),
# with this folder placed at tools/specstorm/.
FROM python:3.12-slim

# PyYAML is only needed for YAML specifications; the tool itself uses the standard library.
RUN pip install --no-cache-dir pyyaml==6.0.2

ENV PYTHONUNBUFFERED=1

RUN mkdir /tool
COPY ./tools/specstorm/specstorm.py /tool/specstorm.py
COPY ./tools/specstorm/entrypoint.sh /tool/entrypoint.sh
RUN chmod +x /tool/entrypoint.sh

ENTRYPOINT ["/tool/entrypoint.sh"]
