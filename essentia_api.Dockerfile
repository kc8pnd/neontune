# neontune-essentia: Essentia + TensorFlow analysis sidecar (essentia_api.py, port 9094).
# glibc base, NOT Alpine: the essentia-tensorflow wheel is manylinux (cp314, manylinux_2_17_x86_64).
FROM python:3.14-slim
# libatomic1 is mandatory: without it `import essentia` fails with
# "ImportError: libatomic.so.1: cannot open shared object file".
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 libsndfile1 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "essentia-tensorflow==2.1b6.dev1438" numpy
WORKDIR /app
COPY essentia_api.py /app/essentia_api.py
# Bake the models in at build time (small; never downloaded per request). The image has no curl:
# essentia_api.py fetches them with urllib.request.
ENV ESSENTIA_MODELS=/models
RUN python3 /app/essentia_api.py --fetch-models /models \
 && python3 -c "import essentia.standard"
EXPOSE 9094
CMD ["python3", "/app/essentia_api.py"]
