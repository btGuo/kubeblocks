ARG HCE_BASE
FROM ${HCE_BASE}
COPY hce.repo /etc/yum.repos.d/hce.repo
RUN dnf -y install bash coreutils findutils grep sed gawk shadow-utils \
    util-linux procps-ng curl ca-certificates gzip tar which tzdata \
    openssl-libs hostname iproute bind-utils jq \
    && dnf clean all \
    && rm -rf /var/cache/dnf
ENV LANG=C.UTF-8
