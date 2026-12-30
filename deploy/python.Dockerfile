# Runs every Python service. The command says which one.
FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
WORKDIR /src
# The dependencies change less often than the code, so they get a layer of their own
COPY pyproject.toml .
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; \
extras = p['optional-dependencies']; print(*p['dependencies'], *(d for k in ('alpaca', 'ib', 'yahoo', 'services') for d in extras[k]), sep='\n')" > requirements.txt \
    && pip install --no-cache-dir --prefix /install -r requirements.txt
COPY . .
RUN pip install --no-cache-dir --no-deps --prefix /install .

FROM python:3.12-slim AS run
COPY --from=build /install /usr/local
RUN useradd --create-home trader && mkdir /data && chown trader /data
USER trader
WORKDIR /app
ENV PYTHONUNBUFFERED=1 GAMMATRADE_HOME=/data
ENTRYPOINT ["python", "-m", "gammatrade.services"]

# Compiles strategies and risk rules in C++: docker compose run --rm build strategies/rules.cpp
FROM run AS compiler
USER root
RUN apt-get update && apt-get install -y --no-install-recommends cmake g++ make && rm -rf /var/lib/apt/lists/*
ENTRYPOINT ["gammatrade", "build"]

FROM run
