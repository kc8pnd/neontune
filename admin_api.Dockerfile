FROM python:3.12-alpine
WORKDIR /app
COPY admin_api.py /app/admin_api.py
EXPOSE 8095
CMD ["python3", "/app/admin_api.py"]
