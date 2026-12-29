FROM python:3.12-alpine
WORKDIR /app
COPY jamendo_api.py /app/jamendo_api.py
EXPOSE 9093
CMD ["python3", "/app/jamendo_api.py"]
