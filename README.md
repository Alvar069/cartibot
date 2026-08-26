# 🤖 CartiBot — Asistente Turístico con IA para Cartagena de Indias

> Aplicación web full-stack que combina Inteligencia Artificial (OpenAI GPT), mapas interactivos en tiempo real y comunicación vía WhatsApp para guiar a turistas en Cartagena de Indias, Colombia.

---

## 🌐 Demo

> _Próximamente disponible en línea_

---

## ✨ Características principales

- 🤖 **Chatbot con IA** — Recomendaciones turísticas personalizadas usando OpenAI GPT
- 🗺️ **Mapas interactivos en tiempo real** — Visualización de rutas y puntos de interés con Leaflet.js
- 📍 **Geocodificación inteligente** — Búsqueda de lugares dentro de los límites de Cartagena (Nominatim)
- 🚗 **Rutas optimizadas** — Cálculo de rutas por modo de transporte con OSRM
- 📱 **Compartir ubicación vía WhatsApp** — El usuario comparte su ubicación GPS en tiempo real con un contacto (Twilio)
- 🆘 **Sistema de emergencias** — Alertas de emergencia con chat bidireccional vía SMS
- 🔐 **Autenticación de usuarios** — Registro, login y gestión de sesiones con JWT
- 📦 **Base de datos PostgreSQL** — Esquema robusto con múltiples tablas relacionales
- 📱 **Diseño responsive** — Funciona en móvil y escritorio

---

## 🛠️ Tech Stack

| Capa | Tecnología |
|------|-----------|
| Backend | Python, Flask |
| Base de datos | PostgreSQL, psycopg2 |
| IA | OpenAI GPT API |
| Mapas | Leaflet.js, Nominatim, OSRM |
| Comunicación | Twilio (WhatsApp + SMS) |
| Frontend | HTML, CSS, JavaScript |
| Autenticación | JWT, Sessions |
| Despliegue | Variables de entorno (.env) |

---

## 📁 Estructura del proyecto

```
cartibot/
├── IA/
│   ├── app.py              # Aplicación principal Flask
│   ├── db_connect.py       # Conexión y gestión de base de datos
│   ├── static/             # Archivos estáticos (CSS, JS, imágenes)
│   └── templates/          # Templates HTML
├── .gitignore
└── README.md
```

---

## ⚙️ Instalación y configuración

### 1. Clona el repositorio

```bash
git clone https://github.com/Alvar069/cartibot.git
cd cartibot
```

### 2. Crea un entorno virtual

```bash
python -m venv venv
source venv/bin/activate      # Linux/Mac
venv\Scripts\activate         # Windows
```

### 3. Instala las dependencias

```bash
pip install -r requirements.txt
```

### 4. Configura las variables de entorno

Crea un archivo `.env` en la raíz del proyecto con las siguientes variables:

```env
# OpenAI
OPENAI_API_KEY=tu_api_key_de_openai

# Twilio
TWILIO_ACCOUNT_SID=tu_account_sid
TWILIO_AUTH_TOKEN=tu_auth_token
TWILIO_PHONE_NUMBER=tu_numero_twilio
TWILIO_WHATSAPP_NUMBER=whatsapp:+14155238886

# Base de datos
DATABASE_URL=postgresql://usuario:contraseña@host:puerto/nombre_db

# Flask
SECRET_KEY=tu_clave_secreta_flask
FLASK_ENV=development
```

### 5. Inicializa la base de datos

```bash
python db_connect.py
```

### 6. Ejecuta la aplicación

```bash
python app.py
```

Abre tu navegador en `http://localhost:5000`

---

## 🔑 APIs y servicios requeridos

| Servicio | Para qué se usa | Link |
|---------|----------------|------|
| OpenAI API | Chatbot con GPT | [platform.openai.com](https://platform.openai.com) |
| Twilio | WhatsApp y SMS | [twilio.com](https://www.twilio.com) |
| PostgreSQL | Base de datos | [postgresql.org](https://www.postgresql.org) |
| Nominatim | Geocodificación | Gratuito, no requiere key |
| OSRM | Cálculo de rutas | Gratuito, no requiere key |

---

## 🚀 Funcionalidades en detalle

### 🤖 Chat con IA
El chatbot usa OpenAI GPT para responder preguntas sobre Cartagena: restaurantes, hoteles, playas, actividades, historia y más. Las respuestas están contextualizadas a la ciudad.

### 🗺️ Mapas en tiempo real
Leaflet.js renderiza el mapa con los puntos de interés que el usuario busca. Las rutas se calculan en tiempo real según el modo de transporte elegido (a pie, en carro, en moto).

### 📱 Compartir ubicación vía WhatsApp
El usuario puede compartir su ubicación GPS actual con cualquier contacto mediante un link que se envía por WhatsApp a través de la API de Twilio. El contacto puede ver la ubicación en tiempo real en un mapa.

### 🆘 Sistema de emergencias
En caso de emergencia, el usuario puede activar una alerta que envía un SMS al contacto registrado con su ubicación exacta e inicia un chat de emergencia bidireccional.

---

## 👨‍💻 Autor

**Alvaro Daniel Reyes Blanco**  
Ingeniero de Software — Universidad de Cartagena  
📧 alvarodanielyt22@gmail.com  
🐙 [github.com/Alvar069](https://github.com/Alvar069)

---

## 📄 Licencia

Este proyecto está bajo uso personal y educativo. Contactar al autor para uso comercial.
