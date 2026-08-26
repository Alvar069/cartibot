import psycopg2
import psycopg2.extras
import os
from dotenv import load_dotenv

# Cargar variables del archivo .env
load_dotenv()

def get_connection():
    try:
        conn = psycopg2.connect(
            host=os.getenv("DB_HOST"),
            port=os.getenv("DB_PORT"),
            dbname=os.getenv("DB_NAME"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD")
        )
        return conn
    except Exception as e:
        print("❌ Error al conectar a la base de datos:", e)
        return None


if __name__ == "__main__":
    conn = get_connection()
    if conn:
        print("✅ Conexión exitosa a PostgreSQL!")
        cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        
        # Consulta de prueba
        cur.execute("SELECT version();")
        row = cur.fetchone()
        print("Versión de PostgreSQL:", row[0])

        cur.close()
        conn.close()