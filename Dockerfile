FROM golang:1.26.11-alpine AS build
ENV CGO_ENABLED=0
WORKDIR /src
COPY go.mod go.sum ./
RUN --mount=type=secret,id=go_ca \
    if [ -r /run/secrets/go_ca ]; then export SSL_CERT_FILE=/run/secrets/go_ca; fi; go mod download
COPY cmd ./cmd
COPY internal ./internal
RUN --mount=type=cache,id=nexuscore-go-build,target=/root/.cache/go-build \
    go build -trimpath -ldflags="-s -w" -o /out/nexus ./cmd/nexus && \
    go build -trimpath -ldflags="-s -w" -o /out/nexusctl ./cmd/nexusctl && \
    go build -trimpath -ldflags="-s -w" -o /out/nexus-sign ./cmd/nexus-sign && \
    go build -trimpath -ldflags="-s -w" -o /out/nexus-notify ./cmd/nexus-notify && \
    go build -trimpath -ldflags="-s -w" -o /out/nexus-webhook ./cmd/nexus-webhook && \
    go build -trimpath -ldflags="-s -w" -o /out/nexus-worker ./cmd/nexus-worker
FROM alpine:3.23
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/ /usr/local/bin/
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/nexus"]
