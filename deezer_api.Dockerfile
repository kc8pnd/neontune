FROM python:3.12-alpine
WORKDIR /app
RUN pip install --no-cache-dir pymysql
COPY deezer_api.py /app/deezer_api.py
EXPOSE 9091
CMD ["python3", "/app/deezer_api.py"]
