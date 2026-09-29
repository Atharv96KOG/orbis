FROM python:3.11-slim
WORKDIR /srv
COPY app/ ./app/
RUN pip install fastapi uvicorn psycopg2-binary
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
