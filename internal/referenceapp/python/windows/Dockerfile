# syntax=docker/dockerfile:1

FROM mcr.microsoft.com/windows-cssc/python:3.11-servercore-ltsc2022

ARG PIP_INDEX_URL

# Move to working directory /build
WORKDIR /build

# The package feed is missing wheel metadata for this transport.
RUN python -m pip install --no-cache-dir --no-binary=opentelemetry-exporter-http-transport prometheus-client opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp-proto-http

# Copy the code into the container
COPY . .

RUN dir

# Export necessary port
EXPOSE 2114

CMD [ "python", "app.py", "--host=0.0.0.0"]
