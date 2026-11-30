FROM golang:1.26.11-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN --mount=type=secret,id=build_ca \
    if [ -f /run/secrets/build_ca ]; then export SSL_CERT_FILE=/run/secrets/build_ca; fi && go mod download
COPY internal/wasmfunc/ ./internal/wasmfunc/
COPY internal/formula/ ./internal/formula/
COPY cmd/nexus-worker/ ./cmd/nexus-worker/
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /worker ./cmd/nexus-worker

FROM scratch
COPY --from=build /worker /worker
USER 65532:65532
ENTRYPOINT ["/worker"]
