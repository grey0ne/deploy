# The build stage runs natively and cross-compiles for the target platform (linux/amd64 in
# production): no emulation on an arm64 developer machine.
FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.24 AS build
ARG TARGETOS TARGETARCH
ARG VERSION=dev
WORKDIR /src
# Standard library only: no go.sum, nothing to download
COPY go.mod ./
COPY *.go ./
COPY testdata ./testdata
RUN CGO_ENABLED=0 go test ./... \
    && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -trimpath \
       -ldflags="-s -w -X main.version=$VERSION" -o /hostmetrics .

FROM alpine:3.24.1
COPY --from=build /hostmetrics /usr/local/bin/hostmetrics
EXPOSE 9100
ENTRYPOINT ["/usr/local/bin/hostmetrics"]
