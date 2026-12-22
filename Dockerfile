FROM python:3.13-slim
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY cdr.py /app/
USER 65534:65534
ENTRYPOINT ["python", "-I", "/app/cdr.py", "--worker"]
