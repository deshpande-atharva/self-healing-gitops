FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
COPY desired-state/ ./desired-state/
ENV PYTHONPATH=/app/src
ENV GITOPS_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "gitops.main"]
