# 部署到 Render 時使用；Codespaces 開發時不需要建置 Docker 映像
FROM python:3.12-slim

# 以 uid 1000 的非 root 使用者執行
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH
WORKDIR $HOME/app

# 使用者斷線後，Solara 預設會保留工作階段，頁面計時器也會繼續執行；
# 設為 2 分鐘，讓斷線的工作階段停止，避免無人觀看時持續檢查快取。
ENV SOLARA_KERNEL_CULL_TIMEOUT=2m

# 先裝套件、再複製程式：只改程式時，不用重裝套件
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .

# Render 會提供 PORT；未提供時使用 7860 埠
EXPOSE 7860 10000
CMD ["sh", "-c", "solara run app.py --host=0.0.0.0 --port=${PORT:-7860} --production"]
