# 🔍 Polymarket Crypto "Public Sales" Monitor

Bot que monitoriza en tiempo real los nuevos mercados de Polymarket en la categoría **Crypto** que contienen keywords como "public sale", "commitments" o "committed", y envía notificaciones instantáneas a Telegram con la imagen del mercado y un enlace directo.

**Menú interactivo en Telegram**: cualquier mensaje al bot abre un menú con botones para:
- 📋 **Keywords** — añadir / quitar palabras clave en caliente (sin reiniciar)
- 📊 **Status** — uptime, último poll, contadores
- 🕒 **Últimos matches** — los 10 mercados más recientes con enlace directo
- ❓ **Ayuda**

---

## ⚡ Quick Start

### 1. Crear el Bot de Telegram

1. Abre Telegram y busca **@BotFather**
2. Envía `/newbot` y sigue las instrucciones
3. Copia el **token** que te da (algo como `7123456789:AAH...`)
4. Envía un mensaje cualquiera a tu bot nuevo
5. Para obtener tu **Chat ID**, visita en el navegador:
   ```
   https://api.telegram.org/bot<TU_TOKEN>/getUpdates
   ```
   Busca `"chat":{"id":123456789}` — ese número es tu Chat ID.

### 2. Configurar el entorno

```bash
# Clonar/descargar el proyecto
cd "Polymaket Public Sales Tracker"

# Copiar el archivo de configuración
cp .env.example .env

# Editar .env con tus credenciales
notepad .env   # Windows
nano .env      # Linux/Mac
```

Rellena en `.env`:
```
TELEGRAM_BOT_TOKEN=7123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TELEGRAM_CHAT_ID=123456789
```

### 3. Instalar dependencias

```bash
pip install -r requirements.txt
```

### 4. Ejecutar

```bash
# Modo test: envía una notificación de prueba
python monitor.py --test

# Modo dry-run: escanea y muestra matches sin enviar a Telegram
python monitor.py --dry-run

# Modo normal: monitorización continua
python monitor.py
```

---

## 🔧 Configuración avanzada

Todas las opciones se configuran en el archivo `.env`:

| Variable | Default | Descripción |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Token del bot de Telegram (obligatorio) |
| `TELEGRAM_CHAT_ID` | — | ID del chat donde enviar notificaciones (obligatorio) |
| `POLL_INTERVAL` | `30` | Intervalo de polling en segundos |
| `KEYWORDS` | `public sale,commitments,committed` | Keywords separadas por coma |

---

## 🏗️ Arquitectura

```
Gamma API ──(poll cada 30s)──▶ Filter Pipeline ──▶ Telegram Bot API
                                    │
                              ┌─────┴─────┐
                              │ Tag=Crypto? │
                              │ Keywords?   │
                              │ Already     │
                              │  seen?      │
                              └─────┬─────┘
                                    │
                              seen_events.json
```

### Comportamiento al arrancar

1. **Envía mensaje de inicio** a Telegram confirmando la configuración
2. **Escaneo completo** de TODOS los mercados activos de Crypto (con paginación)
3. **Notifica** cualquier mercado existente que cumpla los criterios y no se haya visto antes
4. **Entra en modo polling** continuo cada 30 segundos

### Gestión de duplicados

- `seen_events.json` almacena los IDs de eventos ya notificados
- Persiste a disco inmediatamente tras cada notificación exitosa
- Auto-limpieza de entradas con más de 30 días
- Sobrevive reinicios del programa

---

## 🚀 Despliegue 24/7

### Opción A: VPS con systemd (Recomendado)

En un VPS (DigitalOcean, Hetzner, AWS EC2, etc.):

```bash
# 1. Subir el proyecto al servidor
scp -r "Polymaket Public Sales Tracker" user@server:/opt/polymarket-monitor

# 2. Instalar dependencias
ssh user@server
cd /opt/polymarket-monitor
pip3 install -r requirements.txt

# 3. Crear servicio systemd
sudo tee /etc/systemd/system/polymarket-monitor.service << 'EOF'
[Unit]
Description=Polymarket Crypto Public Sales Monitor
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/polymarket-monitor
ExecStart=/usr/bin/python3 /opt/polymarket-monitor/monitor.py
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# 4. Activar y arrancar
sudo systemctl daemon-reload
sudo systemctl enable polymarket-monitor
sudo systemctl start polymarket-monitor

# 5. Ver logs en tiempo real
journalctl -u polymarket-monitor -f
```

### Opción B: Docker

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY monitor.py .
COPY .env .
CMD ["python", "monitor.py"]
```

```bash
docker build -t polymarket-monitor .
docker run -d --restart=always --name polymarket-monitor polymarket-monitor
```

### Opción C: Railway / Render (free tier)

1. Sube el repo a GitHub
2. Conecta con [Railway](https://railway.app) o [Render](https://render.com)
3. Configura las variables de entorno (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`)
4. Deploy automático

---

## 📁 Estructura del proyecto

```
Polymaket Public Sales Tracker/
├── monitor.py          # Script principal
├── .env.example        # Template de configuración
├── .env                # Tu configuración (no subir a git)
├── requirements.txt    # Dependencias Python
├── seen_events.json    # IDs notificados (auto-generado)
├── keywords.json       # Keywords editables desde Telegram (auto-generado)
├── match_history.json  # Histórico de últimos matches (auto-generado)
├── keyword.txt         # Referencia de ejemplo
└── README.md           # Esta documentación
```
