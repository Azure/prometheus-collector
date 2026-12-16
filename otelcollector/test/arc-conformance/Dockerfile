ARG GOLANG_VERSION
FROM mcr.microsoft.com/oss/v2/helm/helm:v3.15.2@sha256:da87c61cbf3d863b125e679df95c6b229dc5fc741db0d886a9027eebe074e5f4 AS helm
FROM mcr.microsoft.com/oss/v2/kubernetes/kubectl:v1.37.4-1@sha256:e9429009554f78f9c5ae393b5eb6d320c34563d6eb4c3440e4bc7529841eebf8 AS kubectl

FROM mcr.microsoft.com/oss/go/microsoft/golang:${GOLANG_VERSION}
ARG GOPROXY
ARG GOPRIVATE
ENV GOTOOLCHAIN=local

COPY --from=helm /usr/bin/helm /usr/local/bin/helm
RUN helm version

RUN go install -v github.com/onsi/ginkgo/v2/ginkgo@v2.27.2

RUN apt-get update && apt-get -y upgrade && \
    apt-get -f -y install curl apt-transport-https lsb-release gnupg python3-pip jq && \
    curl -sL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /etc/apt/trusted.gpg.d/microsoft.asc.gpg && \
    CLI_REPO=$(lsb_release -cs) && \
    echo "deb [arch=amd64] https://packages.microsoft.com/repos/azure-cli/ ${CLI_REPO} main" \
    > /etc/apt/sources.list.d/azure-cli.list && \
    apt-get update && \
    apt-get install -y azure-cli && \
    rm -rf /var/lib/apt/lists/*

COPY --from=kubectl /usr/bin/kubectl /usr/local/bin/kubectl

COPY otelcollector/test/arc-conformance/e2e_tests.sh /
COPY otelcollector/test/ginkgo-e2e ginkgo-e2e/
COPY internal/referenceapp/prometheus-reference-app.yaml /yamls/referenceapp/prometheus-reference-app.yaml
COPY otelcollector/test/test-cluster-yamls/configmaps/ama-metrics-prometheus-config-configmap.yaml /yamls/configmaps/ama-metrics-prometheus-config-configmap.yaml
COPY otelcollector/test/test-cluster-yamls/configmaps/ama-metrics-prometheus-config-node-configmap.yaml /yamls/configmaps/ama-metrics-prometheus-config-node-configmap.yaml
COPY otelcollector/test/test-cluster-yamls/configmaps/ama-metrics-settings-configmap.yaml /yamls/configmaps/ama-metrics-settings-configmap.yaml
COPY otelcollector/test/test-cluster-yamls/customresources/prometheus-reference-app.yaml /yamls/customresources/prometheus-reference-app.yaml
RUN ginkgo build -r ./ginkgo-e2e
RUN mkdir ginkgo-test-binaries && mv ginkgo-e2e/containerstatus/containerstatus.test ginkgo-e2e/livenessprobe/livenessprobe.test ginkgo-e2e/operator/operator.test ginkgo-e2e/prometheusui/prometheusui.test ginkgo-e2e/querymetrics/querymetrics.test ginkgo-test-binaries/

RUN ["chmod", "+x", "/e2e_tests.sh"]
ENTRYPOINT [ "/bin/bash" ]
CMD [ "/e2e_tests.sh" ]