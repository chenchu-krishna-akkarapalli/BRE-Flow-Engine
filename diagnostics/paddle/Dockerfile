FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
    HF_HUB_DISABLE_TELEMETRY=1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && pip check
RUN useradd -m inspector
USER inspector
WORKDIR /inspect
ARG REVISION=241f8bdfc77a7c7bee915a5057aaee58c235a8d3
RUN python -c "import urllib.request as u; [u.urlretrieve('https://huggingface.co/PaddlePaddle/PP-DocLayoutV3/resolve/${REVISION}/inference.'+ext, '/home/inspector/inference.'+ext) for ext in ('json','yml','pdiparams')]"
ENV PYTHONPATH=/inspect
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8046","--no-access-log"]
