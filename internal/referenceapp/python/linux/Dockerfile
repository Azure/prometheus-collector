# syntax=docker/dockerfile:1

FROM mcr.microsoft.com/azurelinux/base/python:3

ARG PIP_INDEX_URL

# Move to working directory /build
WORKDIR /build

# The package feed is missing wheel metadata for this transport.
RUN python3 -m pip install --no-cache-dir --no-binary=opentelemetry-exporter-http-transport prometheus-client opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp-proto-http

# Copy the code into the container
COPY . .

# Export necessary port
EXPOSE 2114

CMD [ "python3", "app.py", "--host=0.0.0.0"]
