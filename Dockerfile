FROM python:3.12-alpine
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
EXPOSE 8085
# The token is read from the environment inside Python, so it never appears in a process argument list.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD ["python", "-c", "import os, urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:8085/health', headers={'Authorization': 'Bearer ' + os.environ['GAME_AGENT_TOKEN']}), timeout=4)"]
CMD ["python", "agent.py"]
