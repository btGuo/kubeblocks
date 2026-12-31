# HCE packaging: /manager is copied byte-for-byte.
ARG ORIGINAL_IMAGE=sha256:594cb3ed27f7f6f260afa246e1bbb70997ce8b5332b18a742ce47e20c78d2469
ARG HCE_RUNTIME=kubeblocks-hce/runtime:3.0-arm64
FROM ${ORIGINAL_IMAGE} AS original
FROM ${HCE_RUNTIME}
LABEL org.opencontainers.image.base.name="Huawei Cloud EulerOS 3.0"
LABEL org.opencontainers.image.source="https://github.com/apecloud/kubeblocks"
LABEL io.hce-rebuild.original.image="docker.io/apecloud/kubeblocks:1.1.0-beta.13"
LABEL io.hce-rebuild.original.digest="sha256:594cb3ed27f7f6f260afa246e1bbb70997ce8b5332b18a742ce47e20c78d2469"
RUN mkdir -p /etc/ssl/certs \
    && ln -sf /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt \
    && (getent group nonroot >/dev/null || groupadd -o -g 65532 nonroot) \
    && (id nonroot >/dev/null 2>&1 || useradd -o -M -u 65532 -g 65532 -d /home/nonroot -s /bin/sh nonroot)
COPY --from=original ["/manager", "/manager"]
ENV PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ENV SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"
ENV OS_NAME=linux OS_FLAVOUR=hce-3.0
ENV LANG=C.UTF-8
WORKDIR /
USER 65532:65532
ENTRYPOINT ["/manager"]
