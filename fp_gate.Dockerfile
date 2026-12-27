FROM python:3.12-alpine
RUN apk add --no-cache chromaprint ffmpeg py3-numpy
WORKDIR /app
COPY fp_lib.py fp_crawl.py fp_gate.py /app/
EXPOSE 9092
CMD ["python3", "/app/fp_gate.py"]
