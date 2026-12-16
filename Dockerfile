FROM python:3.13-slim
RUN pip install --no-cache-dir gunicorn==23.0.0 && mkdir /data && chown 65532:65532 /data
WORKDIR /app
COPY proxy.py cloud.py dashboard.py hosted_ai.py ./
COPY admin/ ./admin/
USER 65532:65532
VOLUME /data
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "32", "proxy:application"]
