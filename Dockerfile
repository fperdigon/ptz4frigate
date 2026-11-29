FROM python:3.12-slim
WORKDIR /app
COPY proxy.py schema.py motion.py verify_readonly.py /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
CMD ["python", "/app/proxy.py"]
