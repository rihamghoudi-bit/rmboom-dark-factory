FROM python:3.12-alpine
WORKDIR /app
COPY *.py ./
ENV PORT=8080 DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
CMD ["python", "-u", "app.py"]
