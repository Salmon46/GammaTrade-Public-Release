FROM debian:trixie-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    cmake g++ libhiredis-dev libprotobuf-dev libspdlog-dev make pkg-config prometheus-cpp-dev protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY cpp cpp
COPY proto proto
COPY services services
RUN cmake -S services/router -B /build && cmake --build /build -j 4 && /build/router_tests

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    libhiredis1.1.0 libprotobuf32t64 libspdlog1.15 prometheus-cpp-dev \
    && rm -rf /var/lib/apt/lists/* && useradd trader
COPY --from=build /build/router /usr/local/bin/router
USER trader
WORKDIR /app
CMD ["router"]
