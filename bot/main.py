import logging
import json
import os
import sqlite3
import requests
from datetime import datetime
from typing import Optional, List, Dict, Any
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes, CallbackQueryHandler, MessageHandler, filters, ConversationHandler
import pytz
from dotenv import load_dotenv

# Cargar variables de entorno
load_dotenv()

# ============ CONFIGURACIÓN ============
TOKEN = os.getenv('TOKEN')
CHANNEL_ID = os.getenv('CHANNEL_ID')
ZONA_HORARIA_STR = os.getenv('ZONA_HORARIA', 'America/Bogota')
PRINTER_URL = os.getenv('PRINTER_URL', 'http://localhost:8000/imprimir')
ZONA_HORARIA = pytz.timezone(ZONA_HORARIA_STR)

# Estados para conversación de productos
(ADD_PRODUCT_NAME, ADD_PRODUCT_CATEGORY, ADD_PRODUCT_STOCK, ADD_PRODUCT_PRICE) = range(4)

# Estados para conversación de reparaciones
(ADD_REPAIR_CLIENT, ADD_REPAIR_PHONE, ADD_REPAIR_DEVICE, ADD_REPAIR_MODEL, 
 ADD_REPAIR_IMEI, ADD_REPAIR_FAULTS, ADD_REPAIR_DETAIL, ADD_REPAIR_PRICE) = range(8)

# Configurar logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ============ BASE DE DATOS ============
DB_PATH = "inventory.db"

def get_db_connection():
    """Obtiene conexión a la base de datos"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_database():
    """Inicializa la base de datos con las tablas necesarias"""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS authorized_users (
            user_id INTEGER PRIMARY KEY,
            username VARCHAR(100),
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_admin BOOLEAN DEFAULT 0
        )
    """)
    # Crear tabla category
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS category (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(250),
            deleted_at TIMESTAMP
        )
    """)
    
    # Crear tabla product
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS product (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(250) NOT NULL,
            category VARCHAR(100),
            stock INTEGER NOT NULL CHECK (stock >= 0),
            price NUMERIC(10, 2) NOT NULL CHECK (price >= 0),
            deleted_at TIMESTAMP
        )
    """)
    
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_product_deleted_at ON product (deleted_at)")
    
    # Crear tabla soldProduct
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS soldProduct (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_name VARCHAR(250),
            sales INTEGER NOT NULL CHECK (sales > 0),
            category VARCHAR(250) NOT NULL,
            sold_at TIMESTAMP,
            price NUMERIC(10, 2) NOT NULL,
            product_id INTEGER NOT NULL,
            FOREIGN KEY (product_id) REFERENCES product (id)
        )
    """)
    
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_soldproduct_sold_at ON soldProduct (sold_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_soldproduct_productid ON soldProduct (product_id)")
    
    # Crear tabla device
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS device (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_name VARCHAR(250),
            number_phone VARCHAR(20),
            device VARCHAR(250),
            model VARCHAR(100),
            price NUMERIC(10, 2) NOT NULL CHECK (price >= 0),
            price_pay NUMERIC(10, 2) CHECK (price_pay >= 0),
            detail VARCHAR(400),
            faults TEXT,
            repair_status VARCHAR(25) NOT NULL DEFAULT 'En Revisión',
            pay BOOLEAN NOT NULL DEFAULT 0,
            output_status BOOLEAN NOT NULL DEFAULT 0,
            imei VARCHAR(15),
            entry_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            exit_date TIMESTAMP,
            warrant_limit TIMESTAMP,
            deleted_at TIMESTAMP,
            CHECK (repair_status IN ('Reparado', 'Sin Solución', 'En Revisión')),
            CHECK (length(imei) = 15 OR imei IS NULL)
        )
    """)
    
    # Crear tabla historyTicket
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS historyTicket (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id INTEGER NOT NULL,
            total_price NUMERIC(10, 2) NOT NULL,
            spare_parts TEXT NOT NULL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (device_id) REFERENCES device (id)
        )
    """)
    
    conn.commit()
    conn.close()
    logger.info("Base de datos inicializada correctamente")

# Agregar esta función para crear la tabla de usuarios
def init_auth_table():
    conn = get_db_connection()
    cursor = conn.cursor() 
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS authorized_users (
            user_id INTEGER PRIMARY KEY,
            username VARCHAR(100),
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_admin BOOLEAN DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()
# Validar usuario
def require_auth(func):
    """Decorador para verificar si el usuario está autorizado"""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user_id = update.effective_user.id
        
        # Verificar si es el admin principal
        admin_id = int(os.getenv('ADMIN_USER_ID', 0))
        if user_id == admin_id:
            return await func(update, context, *args, **kwargs)
        
        # Verificar en base de datos
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM authorized_users WHERE user_id = ?", (user_id,))
        user = cursor.fetchone()
        conn.close()
        
        if user:
            return await func(update, context, *args, **kwargs)
        else:
            await update.message.reply_text("❌ No tienes autorización para usar este bot.")
            return ConversationHandler.END if hasattr(func, '__name__') else None
    
    return wrapper

# ============ FUNCIONES DE IMPRESIÓN ============
def enviar_a_impresora(operaciones):
    """Envía operaciones al servicio de impresión"""
    try:
        response = requests.post(PRINTER_URL, json={"operaciones": operaciones}, timeout=10)
        if response.status_code == 200:
            return True, "✅ Ticket enviado a impresora"
        else:
            return False, f"❌ Error en impresora: {response.status_code}"
    except Exception as e:
        logger.error(f"Error al imprimir: {e}")
        return False, f"❌ Error de conexión: {e}"

def generar_ticket_venta(venta_data):
    """Genera las operaciones para un ticket de venta"""
    operaciones = []
    
    # Encabezado
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "TextoGrande", "argumentos": []})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["TICKET DE VENTA"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "TextoNormal", "argumentos": []})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Fecha y hora
    ahora = datetime.now(ZONA_HORARIA)
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [0]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Fecha: {ahora.strftime('%d/%m/%Y %H:%M')}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Línea separadora
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Datos del cliente
    if venta_data.get('client_name'):
        operaciones.append({"nombre": "Negrita", "argumentos": [True]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": ["Cliente:"]})
        operaciones.append({"nombre": "Negrita", "argumentos": [False]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [venta_data['client_name']]})
        operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Productos
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["Productos:"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    for item in venta_data['items']:
        texto = f"{item['cantidad']}x {item['nombre']}"
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [texto]})
        operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [2]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"${item['subtotal']:,.2f}"]})
        operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [0]})
        operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Total
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [2]})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"TOTAL: ${venta_data['total']:,.2f}"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    # Pie de página
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["¡Gracias por su compra!"]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    return operaciones

def generar_ticket_reparacion(repair_data):
    """Genera las operaciones para un ticket de reparación"""
    operaciones = []
    
    # Encabezado
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "TextoGrande", "argumentos": []})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["ORDEN DE REPARACIÓN"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "TextoNormal", "argumentos": []})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Número de orden
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [0]})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"N° ORDEN: {repair_data['id']}"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Fecha
    ahora = datetime.now(ZONA_HORARIA)
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Fecha: {ahora.strftime('%d/%m/%Y %H:%M')}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Línea separadora
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Datos del cliente
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["DATOS DEL CLIENTE:"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Nombre: {repair_data['client_name']}"]})
    if repair_data.get('number_phone'):
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Teléfono: {repair_data['number_phone']}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Datos del equipo
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["DATOS DEL EQUIPO:"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Dispositivo: {repair_data['device']}"]})
    if repair_data.get('model'):
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Modelo: {repair_data['model']}"]})
    if repair_data.get('imei'):
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"IMEI: {repair_data['imei']}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Fallas reportadas
    if repair_data.get('faults'):
        operaciones.append({"nombre": "Negrita", "argumentos": [True]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": ["FALLAS REPORTADAS:"]})
        operaciones.append({"nombre": "Negrita", "argumentos": [False]})
        if isinstance(repair_data['faults'], list):
            for fault in repair_data['faults']:
                operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"- {fault}"]})
        else:
            operaciones.append({"nombre": "EscribirTexto", "argumentos": [repair_data['faults']]})
        operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Detalles adicionales
    if repair_data.get('detail'):
        operaciones.append({"nombre": "Negrita", "argumentos": [True]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": ["DETALLES ADICIONALES:"]})
        operaciones.append({"nombre": "Negrita", "argumentos": [False]})
        operaciones.append({"nombre": "EscribirTexto", "argumentos": [repair_data['detail']]})
        operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Información de pago
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"PRESUPUESTO: ${repair_data['price']:,.2f}"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    # Pie de página
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["Presente este ticket para reclamar su equipo"]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    return operaciones

def generar_ticket_pago(repair_data):
    """Genera las operaciones para un ticket de pago de reparación"""
    operaciones = []
    
    # Encabezado
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "TextoGrande", "argumentos": []})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["COMPROBANTE DE PAGO"]})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "TextoNormal", "argumentos": []})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Fecha y orden
    ahora = datetime.now(ZONA_HORARIA)
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [0]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Orden N°: {repair_data['id']}"]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Fecha: {ahora.strftime('%d/%m/%Y %H:%M')}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Datos
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Cliente: {repair_data['client_name']}"]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"Equipo: {repair_data['device']} {repair_data.get('model', '')}"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["-" * 32]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    
    # Monto
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [2]})
    operaciones.append({"nombre": "Negrita", "argumentos": [True]})
    operaciones.append({"nombre": "TextoGrande", "argumentos": []})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": [f"TOTAL: ${repair_data['price']:,.2f}"]})
    operaciones.append({"nombre": "TextoNormal", "argumentos": []})
    operaciones.append({"nombre": "Negrita", "argumentos": [False]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    # Mensaje
    operaciones.append({"nombre": "EstablecerAlineacion", "argumentos": [1]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["¡Gracias por su pago!"]})
    operaciones.append({"nombre": "Feed", "argumentos": [1]})
    operaciones.append({"nombre": "EscribirTexto", "argumentos": ["Su equipo está listo para ser entregado"]})
    operaciones.append({"nombre": "Feed", "argumentos": [2]})
    
    return operaciones

# ============ FUNCIONES AUXILIARES ============
def format_currency(amount):
    """Formatea un número como moneda"""
    return f"${amount:,.2f}"

def parse_json_field(field):
    """Parsea un campo JSON de SQLite"""
    if field:
        return json.loads(field)
    return None

# ============ MANEJADORES DE COMANDOS ============
# Comando para agregar usuario (solo admin)
async def add_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Agrega un usuario autorizado (solo admin)"""
    user_id = update.effective_user.id
    admin_id = int(os.getenv('ADMIN_USER_ID', 0))
    
    if user_id != admin_id:
        await update.message.reply_text("❌ Solo el administrador puede agregar usuarios.")
        return
    
    try:
        # Uso: /adduser 123456789 nombre_usuario
        new_user_id = int(context.args[0])
        username = context.args[1] if len(context.args) > 1 else "Sin nombre"
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO authorized_users (user_id, username)
            VALUES (?, ?)
        """, (new_user_id, username))
        conn.commit()
        conn.close()
        
        await update.message.reply_text(f"✅ Usuario {username} (ID: {new_user_id}) agregado correctamente.")
    except:
        await update.message.reply_text("❌ Uso: /adduser <user_id> <nombre>")

# Comando para listar usuarios (solo admin)
async def list_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lista los usuarios autorizados (solo admin)"""
    user_id = update.effective_user.id
    admin_id = int(os.getenv('ADMIN_USER_ID', 0))
    
    if user_id != admin_id:
        await update.message.reply_text("❌ Solo el administrador puede ver la lista de usuarios.")
        return
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, username, added_at FROM authorized_users ORDER BY added_at")
    users = cursor.fetchall()
    conn.close()
    
    if not users:
        await update.message.reply_text("📋 No hay usuarios autorizados.")
        return
    
    text = "👥 *Usuarios Autorizados*\n\n"
    for user in users:
        text += f"🆔 {user['user_id']} - {user['username']}\n"
        text += f"📅 {user['added_at'][:16]}\n\n"
    
    await update.message.reply_text(text, parse_mode='Markdown')

# Comando para eliminar usuario (solo admin)
async def remove_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Elimina un usuario autorizado (solo admin)"""
    user_id = update.effective_user.id
    admin_id = int(os.getenv('ADMIN_USER_ID', 0))
    
    if user_id != admin_id:
        await update.message.reply_text("❌ Solo el administrador puede eliminar usuarios.")
        return
    
    try:
        user_to_remove = int(context.args[0])
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM authorized_users WHERE user_id = ?", (user_to_remove,))
        conn.commit()
        conn.close()
        
        await update.message.reply_text(f"✅ Usuario {user_to_remove} eliminado correctamente.")
    except:
        await update.message.reply_text("❌ Uso: /removeuser <user_id>")
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Comando /start - Menú principal"""
    keyboard = [
        [InlineKeyboardButton("📦 Productos", callback_data="menu_productos")],
        [InlineKeyboardButton("🔧 Reparaciones", callback_data="menu_reparaciones")],
        [InlineKeyboardButton("💰 Ventas", callback_data="menu_ventas")],
        [InlineKeyboardButton("📈 Estadísticas", callback_data="menu_estadisticas")],
        [InlineKeyboardButton("🖨️ Probar impresora", callback_data="test_printer")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "🏪 *Sistema de Gestión de Inventario y Reparaciones* 🏪\n\n"
        "Bienvenido al sistema. Selecciona una opción para comenzar:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

# ============ PRODUCTOS ============
async def menu_productos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menú de gestión de productos"""
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("➕ Agregar producto", callback_data="add_product")],
        [InlineKeyboardButton("📋 Listar productos", callback_data="list_products")],
        [InlineKeyboardButton("📦 Actualizar stock", callback_data="update_stock")],
        [InlineKeyboardButton("◀️ Volver", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "📦 *Gestión de Productos*\n\n"
        "Selecciona una opción:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def list_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lista todos los productos activos"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, name, category, stock, price 
        FROM product 
        WHERE deleted_at IS NULL 
        ORDER BY category, name
    """)
    products = cursor.fetchall()
    conn.close()
    
    if not products:
        text = "📦 *No hay productos registrados*"
    else:
        text = "📦 *Lista de Productos*\n\n"
        current_category = None
        for product in products:
            if product['category'] != current_category:
                current_category = product['category']
                text += f"\n*📁 {current_category}:*\n"
            
            text += f"• *{product['name']}* - Stock: {product['stock']} - {format_currency(product['price'])} (ID: {product['id']})\n"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_productos")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def update_stock_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia el proceso de actualizar stock"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'update_stock'
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="menu_productos")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "📦 *Actualizar stock*\n\n"
        "Envía el ID del producto y el nuevo stock:\n"
        "`ID | Nuevo Stock`\n\n"
        "Ejemplo:\n"
        "`1 | 25`",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_update_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la actualización de stock"""
    if context.user_data.get('action') != 'update_stock':
        return
    
    try:
        text = update.message.text
        parts = text.split('|')
        
        if len(parts) != 2:
            await update.message.reply_text("❌ Formato incorrecto. Usa: ID | Nuevo Stock")
            return
        
        product_id = int(parts[0].strip())
        new_stock = int(parts[1].strip())
        
        if new_stock < 0:
            await update.message.reply_text("❌ El stock no puede ser negativo")
            return
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("UPDATE product SET stock = ? WHERE id = ? AND deleted_at IS NULL", (new_stock, product_id))
        
        if cursor.rowcount == 0:
            await update.message.reply_text("❌ Producto no encontrado")
            conn.close()
            return
        
        conn.commit()
        
        cursor.execute("SELECT name FROM product WHERE id = ?", (product_id,))
        product = cursor.fetchone()
        conn.close()
        
        await update.message.reply_text(
            f"✅ *Stock actualizado!*\n\n"
            f"📦 *Producto:* {product['name']}\n"
            f"📊 *Nuevo stock:* {new_stock}",
            parse_mode='Markdown'
        )
        
        context.user_data.pop('action')
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        logger.error(f"Error en handle_update_stock: {e}")

# ============ REPARACIONES ============
async def menu_reparaciones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menú de gestión de reparaciones"""
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("➕ Registrar reparación", callback_data="add_repair")],
        [InlineKeyboardButton("📋 Listar reparaciones", callback_data="list_repairs")],
        [InlineKeyboardButton("🔧 Actualizar estado", callback_data="update_repair_status")],
        [InlineKeyboardButton("💰 Registrar pago", callback_data="register_payment")],
        [InlineKeyboardButton("🖨️ Imprimir ticket", callback_data="print_repair_ticket")],
        [InlineKeyboardButton("◀️ Volver", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "🔧 *Gestión de Reparaciones*\n\n"
        "Selecciona una opción:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def list_repairs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lista todas las reparaciones activas"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, client_name, device, model, price, repair_status, pay, entry_date
        FROM device
        WHERE deleted_at IS NULL
        ORDER BY entry_date DESC
        LIMIT 20
    """)
    repairs = cursor.fetchall()
    conn.close()
    
    if not repairs:
        text = "🔧 *No hay reparaciones registradas*"
    else:
        text = "🔧 *Reparaciones recientes*\n\n"
        for repair in repairs:
            status_emoji = {
                'En Revisión': '🔍',
                'Reparado': '✅',
                'Sin Solución': '❌'
            }.get(repair['repair_status'], '⚙️')
            
            pay_status = "💸 Pendiente" if not repair['pay'] else "💰 Pagado"
            
            text += f"{status_emoji} *ID {repair['id']}*\n"
            text += f"👤 {repair['client_name']} - {repair['device']} {repair['model'] or ''}\n"
            text += f"💰 {format_currency(repair['price'])} - {pay_status}\n"
            text += f"📊 {repair['repair_status']}\n"
            text += f"📅 {repair['entry_date'][:16]}\n\n"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_reparaciones")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def print_repair_ticket_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia la impresión de ticket de reparación"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'print_repair_ticket'
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="menu_reparaciones")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "🖨️ *Imprimir ticket de reparación*\n\n"
        "Envía el ID de la reparación:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_print_repair_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la impresión de ticket de reparación"""
    if context.user_data.get('action') != 'print_repair_ticket':
        return
    
    try:
        repair_id = int(update.message.text.strip())
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, client_name, number_phone, device, model, price, detail, faults, imei, repair_status
            FROM device
            WHERE id = ? AND deleted_at IS NULL
        """, (repair_id,))
        
        repair = cursor.fetchone()
        conn.close()
        
        if not repair:
            await update.message.reply_text("❌ Reparación no encontrada")
            return
        
        # Preparar datos para el ticket
        repair_data = {
            'id': repair['id'],
            'client_name': repair['client_name'],
            'number_phone': repair['number_phone'],
            'device': repair['device'],
            'model': repair['model'],
            'price': repair['price'],
            'detail': repair['detail'],
            'faults': parse_json_field(repair['faults']) or [],
            'imei': repair['imei'],
            'repair_status': repair['repair_status']
        }
        
        # Generar y enviar ticket
        operaciones = generar_ticket_reparacion(repair_data)
        success, message = enviar_a_impresora(operaciones)
        
        if success:
            await update.message.reply_text(
                f"✅ *Ticket impreso correctamente*\n\n"
                f"🆔 Orden N°: {repair_data['id']}\n"
                f"👤 Cliente: {repair_data['client_name']}",
                parse_mode='Markdown'
            )
        else:
            await update.message.reply_text(f"❌ {message}")
        
        context.user_data.pop('action')
        
    except ValueError:
        await update.message.reply_text("❌ ID inválido. Envía un número válido")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        logger.error(f"Error en handle_print_repair_ticket: {e}")

async def register_payment_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia el registro de pago"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'register_payment'
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="menu_reparaciones")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "💰 *Registrar pago de reparación*\n\n"
        "Envía el ID de la reparación:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_register_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja el registro de pago"""
    if context.user_data.get('action') != 'register_payment':
        return
    
    try:
        repair_id = int(update.message.text.strip())
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, client_name, device, model, price, repair_status
            FROM device
            WHERE id = ? AND deleted_at IS NULL
        """, (repair_id,))
        
        repair = cursor.fetchone()
        
        if not repair:
            await update.message.reply_text("❌ Reparación no encontrada")
            conn.close()
            return
        
        if repair['repair_status'] != 'Reparado':
            await update.message.reply_text(
                f"⚠️ *No se puede registrar el pago*\n\n"
                f"El equipo está en estado: {repair['repair_status']}\n"
                f"Para poder pagar, el estado debe ser 'Reparado'",
                parse_mode='Markdown'
            )
            conn.close()
            return
        
        if repair['price'] <= 0:
            await update.message.reply_text("❌ El precio de la reparación no es válido")
            conn.close()
            return
        
        # Actualizar el pago
        cursor.execute("""
            UPDATE device 
            SET pay = 1, price_pay = price, exit_date = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (repair_id,))
        
        conn.commit()
        conn.close()
        
        # Preparar datos para ticket de pago
        payment_data = {
            'id': repair['id'],
            'client_name': repair['client_name'],
            'device': repair['device'],
            'model': repair['model'],
            'price': repair['price']
        }
        
        # Imprimir ticket de pago
        operaciones = generar_ticket_pago(payment_data)
        success, message = enviar_a_impresora(operaciones)
        
        if success:
            await update.message.reply_text(
                f"✅ *Pago registrado exitosamente!*\n\n"
                f"🆔 Orden N°: {repair['id']}\n"
                f"👤 Cliente: {repair['client_name']}\n"
                f"💰 Monto: {format_currency(repair['price'])}\n"
                f"🖨️ {message}",
                parse_mode='Markdown'
            )
        else:
            await update.message.reply_text(
                f"✅ *Pago registrado exitosamente!*\n\n"
                f"🆔 Orden N°: {repair['id']}\n"
                f"👤 Cliente: {repair['client_name']}\n"
                f"💰 Monto: {format_currency(repair['price'])}\n"
                f"⚠️ {message}",
                parse_mode='Markdown'
            )
        
        context.user_data.pop('action')
        
    except ValueError:
        await update.message.reply_text("❌ ID inválido. Envía un número válido")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        logger.error(f"Error en handle_register_payment: {e}")

# ============ REGISTRO DE PRODUCTOS CON CONVERSACIÓN ============
async def add_product_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia el registro de un producto con preguntas"""
    query = update.callback_query
    await query.answer()
    
    await query.edit_message_text(
        "➕ *Registrar nuevo producto*\n\n"
        "Por favor, responde las siguientes preguntas.\n\n"
        "📝 *¿Cuál es el nombre del producto?*\n\n"
        "Ejemplo: *Smartphone Samsung Galaxy A52*",
        parse_mode='Markdown'
    )
    return ADD_PRODUCT_NAME

async def add_product_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el nombre del producto"""
    context.user_data['product_name'] = update.message.text
    
    await update.message.reply_text(
        "📁 *¿Cuál es la categoría del producto?*\n\n"
        "Ejemplo: *Electrónica*, *Repuestos*, *Accesorios*",
        parse_mode='Markdown'
    )
    return ADD_PRODUCT_CATEGORY

async def add_product_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe la categoría del producto"""
    context.user_data['product_category'] = update.message.text
    
    await update.message.reply_text(
        "📊 *¿Cuál es el stock inicial?*\n\n"
        "Ingresa solo el número (ejemplo: *10*)",
        parse_mode='Markdown'
    )
    return ADD_PRODUCT_STOCK

async def add_product_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el stock del producto"""
    try:
        stock = int(update.message.text)
        if stock < 0:
            await update.message.reply_text("❌ El stock no puede ser negativo. Intenta de nuevo:")
            return ADD_PRODUCT_STOCK
        
        context.user_data['product_stock'] = stock
        
        await update.message.reply_text(
            "💰 *¿Cuál es el precio del producto?*\n\n"
            "Ingresa solo el número (ejemplo: *50000* para $50,000)",
            parse_mode='Markdown'
        )
        return ADD_PRODUCT_PRICE
    except ValueError:
        await update.message.reply_text("❌ Por favor, ingresa un número válido para el stock:")
        return ADD_PRODUCT_STOCK

async def add_product_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el precio y guarda el producto"""
    try:
        price = float(update.message.text)
        if price < 0:
            await update.message.reply_text("❌ El precio no puede ser negativo. Intenta de nuevo:")
            return ADD_PRODUCT_PRICE
        
        # Guardar en base de datos
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Verificar si la categoría existe
        cursor.execute("SELECT id FROM category WHERE name = ? AND deleted_at IS NULL", 
                      (context.user_data['product_category'],))
        if not cursor.fetchone():
            cursor.execute("INSERT INTO category (name) VALUES (?)", 
                         (context.user_data['product_category'],))
        
        cursor.execute("""
            INSERT INTO product (name, category, stock, price)
            VALUES (?, ?, ?, ?)
        """, (
            context.user_data['product_name'],
            context.user_data['product_category'],
            context.user_data['product_stock'],
            price
        ))
        
        conn.commit()
        product_id = cursor.lastrowid
        conn.close()
        
        await update.message.reply_text(
            f"✅ *Producto agregado exitosamente!*\n\n"
            f"📦 *Nombre:* {context.user_data['product_name']}\n"
            f"📁 *Categoría:* {context.user_data['product_category']}\n"
            f"📊 *Stock:* {context.user_data['product_stock']}\n"
            f"💰 *Precio:* {format_currency(price)}\n"
            f"🆔 *ID:* {product_id}",
            parse_mode='Markdown'
        )
        
        # Limpiar datos de usuario
        context.user_data.clear()
        
        # Volver al menú de productos
        keyboard = [[InlineKeyboardButton("◀️ Volver al menú", callback_data="menu_productos")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await update.message.reply_text(
            "¿Qué deseas hacer ahora?",
            reply_markup=reply_markup
        )
        
        return ConversationHandler.END
        
    except ValueError:
        await update.message.reply_text("❌ Por favor, ingresa un número válido para el precio:")
        return ADD_PRODUCT_PRICE
    except Exception as e:
        await update.message.reply_text(f"❌ Error al guardar: {e}")
        return ConversationHandler.END

# ============ REGISTRO DE REPARACIONES CON CONVERSACIÓN ============
async def add_repair_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia el registro de una reparación con preguntas"""
    query = update.callback_query
    await query.answer()
    
    await query.edit_message_text(
        "🔧 *Registrar nueva reparación*\n\n"
        "Por favor, responde las siguientes preguntas.\n\n"
        "👤 *¿Nombre del cliente?*",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_CLIENT

async def add_repair_client(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el nombre del cliente"""
    context.user_data['repair_client'] = update.message.text
    
    await update.message.reply_text(
        "📞 *¿Teléfono del cliente?* (opcional)\n\n"
        "Puedes enviar 'ninguno' para omitir:",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_PHONE

async def add_repair_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el teléfono del cliente"""
    phone = update.message.text
    if phone.lower() == 'ninguno':
        context.user_data['repair_phone'] = None
    else:
        context.user_data['repair_phone'] = phone
    
    await update.message.reply_text(
        "📱 *¿Qué dispositivo trae a reparar?*\n\n"
        "Ejemplo: *Smartphone*, *Tablet*, *Laptop*",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_DEVICE

async def add_repair_device(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el tipo de dispositivo"""
    context.user_data['repair_device'] = update.message.text
    
    await update.message.reply_text(
        "🏷️ *¿Modelo del dispositivo?* (opcional)\n\n"
        "Ejemplo: *Samsung A52*, *iPhone 12*\n"
        "Envía 'ninguno' para omitir:",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_MODEL

async def add_repair_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el modelo del dispositivo"""
    model = update.message.text
    if model.lower() == 'ninguno':
        context.user_data['repair_model'] = None
    else:
        context.user_data['repair_model'] = model
    
    await update.message.reply_text(
        "🔢 *¿IMEI del dispositivo?* (opcional, 15 dígitos)\n\n"
        "Ejemplo: *123456789012345*\n"
        "Envía 'ninguno' para omitir:",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_IMEI

async def add_repair_imei(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el IMEI del dispositivo"""
    imei = update.message.text
    if imei.lower() == 'ninguno':
        context.user_data['repair_imei'] = None
    else:
        if len(imei) != 15 or not imei.isdigit():
            await update.message.reply_text(
                "❌ IMEI inválido. Debe tener 15 dígitos numéricos.\n"
                "Intenta de nuevo o envía 'ninguno' para omitir:"
            )
            return ADD_REPAIR_IMEI
        context.user_data['repair_imei'] = imei
    
    await update.message.reply_text(
        "⚠️ *¿Qué fallas presenta el dispositivo?*\n\n"
        "Describe las fallas, puedes separarlas con comas.\n"
        "Ejemplo: *Pantalla rota, No enciende, Batería no carga*",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_FAULTS

async def add_repair_faults(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe las fallas del dispositivo"""
    faults_text = update.message.text
    # Convertir a lista si hay comas
    if ',' in faults_text:
        faults = [f.strip() for f in faults_text.split(',')]
    else:
        faults = [faults_text]
    
    context.user_data['repair_faults'] = faults
    
    await update.message.reply_text(
        "📝 *¿Detalles adicionales?* (opcional)\n\n"
        "Información extra sobre el equipo o el problema.\n"
        "Envía 'ninguno' para omitir:",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_DETAIL

async def add_repair_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe detalles adicionales"""
    detail = update.message.text
    if detail.lower() == 'ninguno':
        context.user_data['repair_detail'] = None
    else:
        context.user_data['repair_detail'] = detail
    
    await update.message.reply_text(
        "💰 *¿Precio de la reparación?*\n\n"
        "Ingresa solo el número (ejemplo: *50000* para $50,000)",
        parse_mode='Markdown'
    )
    return ADD_REPAIR_PRICE

async def add_repair_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recibe el precio y guarda la reparación"""
    try:
        price = float(update.message.text)
        if price < 0:
            await update.message.reply_text("❌ El precio no puede ser negativo. Intenta de nuevo:")
            return ADD_REPAIR_PRICE
        
        # Guardar en base de datos
        conn = get_db_connection()
        cursor = conn.cursor()
        
        faults_json = json.dumps(context.user_data['repair_faults'])
        
        cursor.execute("""
            INSERT INTO device (
                client_name, number_phone, device, model, price, 
                detail, faults, imei, repair_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            context.user_data['repair_client'],
            context.user_data.get('repair_phone'),
            context.user_data['repair_device'],
            context.user_data.get('repair_model'),
            price,
            context.user_data.get('repair_detail'),
            faults_json,
            context.user_data.get('repair_imei'),
            'En Revisión'
        ))
        
        conn.commit()
        device_id = cursor.lastrowid
        
        # Obtener datos para el ticket
        cursor.execute("""
            SELECT id, client_name, number_phone, device, model, price, detail, faults, imei, repair_status
            FROM device WHERE id = ?
        """, (device_id,))
        repair = cursor.fetchone()
        conn.close()
        
        # Preparar datos para imprimir ticket
        repair_data = {
            'id': repair['id'],
            'client_name': repair['client_name'],
            'number_phone': repair['number_phone'],
            'device': repair['device'],
            'model': repair['model'],
            'price': repair['price'],
            'detail': repair['detail'],
            'faults': parse_json_field(repair['faults']) or [],
            'imei': repair['imei'],
            'repair_status': repair['repair_status']
        }
        
        # Imprimir ticket
        operaciones = generar_ticket_reparacion(repair_data)
        success, message = enviar_a_impresora(operaciones)
        
        await update.message.reply_text(
            f"✅ *Reparación registrada exitosamente!*\n\n"
            f"🆔 *ID:* {device_id}\n"
            f"👤 *Cliente:* {context.user_data['repair_client']}\n"
            f"📱 *Dispositivo:* {context.user_data['repair_device']}\n"
            f"💰 *Precio:* {format_currency(price)}\n"
            f"🔧 *Estado:* En Revisión\n"
            f"🖨️ *Ticket:* {message}",
            parse_mode='Markdown'
        )
        
        # Limpiar datos de usuario
        context.user_data.clear()
        
        # Volver al menú de reparaciones
        keyboard = [[InlineKeyboardButton("◀️ Volver al menú", callback_data="menu_reparaciones")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await update.message.reply_text(
            "¿Qué deseas hacer ahora?",
            reply_markup=reply_markup
        )
        
        return ConversationHandler.END
        
    except ValueError:
        await update.message.reply_text("❌ Por favor, ingresa un número válido para el precio:")
        return ADD_REPAIR_PRICE
    except Exception as e:
        await update.message.reply_text(f"❌ Error al guardar: {e}")
        return ConversationHandler.END

# ============ VENTAS ============
async def menu_ventas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menú de gestión de ventas"""
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("💰 Registrar venta", callback_data="register_sale")],
        [InlineKeyboardButton("📊 Ver ventas del día", callback_data="daily_sales")],
        [InlineKeyboardButton("📅 Ver ventas del mes", callback_data="monthly_sales")],
        [InlineKeyboardButton("◀️ Volver", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "💰 *Gestión de Ventas*\n\n"
        "Selecciona una opción:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def register_sale_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia el registro de una venta"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'register_sale'
    context.user_data['sale_items'] = []
    
    keyboard = [
        [InlineKeyboardButton("➕ Agregar producto", callback_data="add_sale_item")],
        [InlineKeyboardButton("✅ Finalizar venta", callback_data="finish_sale")],
        [InlineKeyboardButton("❌ Cancelar", callback_data="menu_ventas")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "💰 *Registrar nueva venta*\n\n"
        "Usa los botones para agregar productos a la venta.\n"
        "Cuando termines, presiona 'Finalizar venta'.",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def add_sale_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Agrega un producto a la venta"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'add_sale_item'
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="register_sale")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "➕ *Agregar producto a la venta*\n\n"
        "Envía los datos en el formato:\n"
        "`ID del producto | Cantidad`\n\n"
        "Ejemplo:\n"
        "`1 | 2`",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_add_sale_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la adición de un producto a la venta"""
    if context.user_data.get('action') != 'add_sale_item':
        return
    
    try:
        text = update.message.text
        parts = text.split('|')
        
        if len(parts) != 2:
            await update.message.reply_text("❌ Formato incorrecto. Usa: ID | Cantidad")
            return
        
        product_id = int(parts[0].strip())
        quantity = int(parts[1].strip())
        
        if quantity <= 0:
            await update.message.reply_text("❌ La cantidad debe ser mayor a 0")
            return
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, price, stock FROM product WHERE id = ? AND deleted_at IS NULL", (product_id,))
        product = cursor.fetchone()
        conn.close()
        
        if not product:
            await update.message.reply_text("❌ Producto no encontrado")
            return
        
        if product['stock'] < quantity:
            await update.message.reply_text(f"❌ Stock insuficiente. Stock disponible: {product['stock']}")
            return
        
        # Agregar a la lista de items
        if 'sale_items' not in context.user_data:
            context.user_data['sale_items'] = []
        
        context.user_data['sale_items'].append({
            'id': product['id'],
            'nombre': product['name'],
            'cantidad': quantity,
            'precio_unitario': product['price'],
            'subtotal': product['price'] * quantity
        })
        
        total = sum(item['subtotal'] for item in context.user_data['sale_items'])
        
        # Mostrar resumen actual
        resumen = "📊 *Resumen de venta actual:*\n\n"
        for item in context.user_data['sale_items']:
            resumen += f"• {item['cantidad']}x {item['nombre']} - {format_currency(item['subtotal'])}\n"
        resumen += f"\n*Total: {format_currency(total)}*"
        
        keyboard = [
            [InlineKeyboardButton("➕ Agregar otro producto", callback_data="add_sale_item")],
            [InlineKeyboardButton("✅ Finalizar venta", callback_data="finish_sale")],
            [InlineKeyboardButton("❌ Cancelar", callback_data="menu_ventas")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"✅ *Producto agregado:* {quantity}x {product['name']}\n\n{resumen}",
            parse_mode='Markdown',
            reply_markup=reply_markup
        )
        
        context.user_data.pop('action')
        
    except ValueError:
        await update.message.reply_text("❌ ID o cantidad inválidos")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        logger.error(f"Error en handle_add_sale_item: {e}")

async def finish_sale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Finaliza la venta y la registra en la base de datos"""
    query = update.callback_query
    await query.answer()
    
    if not context.user_data.get('sale_items'):
        await query.edit_message_text("❌ No hay productos en la venta")
        return
    
    context.user_data['action'] = 'finish_sale'
    
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="register_sale")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "💰 *Finalizar venta*\n\n"
        "Envía el nombre del cliente (opcional, presiona /skip para omitir):",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_finish_sale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la finalización de la venta"""
    if context.user_data.get('action') != 'finish_sale':
        return
    
    try:
        client_name = None
        if update.message.text != '/skip':
            client_name = update.message.text
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        total = 0
        for item in context.user_data['sale_items']:
            subtotal = item['cantidad'] * item['precio_unitario']
            total += subtotal
            
            # Actualizar stock
            cursor.execute("UPDATE product SET stock = stock - ? WHERE id = ?", (item['cantidad'], item['id']))
            
            # Registrar en soldProduct
            cursor.execute("""
                INSERT INTO soldProduct (client_name, sales, category, price, product_id)
                VALUES (?, ?, ?, ?, ?)
            """, (client_name, item['cantidad'], item['nombre'], subtotal, item['id']))
        
        conn.commit()
        conn.close()
        
        # Preparar datos para ticket
        venta_data = {
            'client_name': client_name,
            'items': context.user_data['sale_items'],
            'total': total,
            'metodo_pago': 'Efectivo'
        }
        
        # Generar e imprimir ticket
        operaciones = generar_ticket_venta(venta_data)
        success, message = enviar_a_impresora(operaciones)
        
        await update.message.reply_text(
            f"✅ *Venta registrada exitosamente!*\n\n"
            f"💰 *Total: {format_currency(total)}*\n"
            f"🖨️ {message}",
            parse_mode='Markdown'
        )
        
        # Limpiar datos de venta
        context.user_data.pop('action')
        context.user_data.pop('sale_items')
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        logger.error(f"Error en handle_finish_sale: {e}")

# ============ ESTADÍSTICAS ============
async def menu_estadisticas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menú de estadísticas"""
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("📊 Productos más vendidos", callback_data="top_products")],
        [InlineKeyboardButton("💰 Ingresos totales", callback_data="total_income")],
        [InlineKeyboardButton("🔧 Reparaciones completadas", callback_data="repairs_stats")],
        [InlineKeyboardButton("◀️ Volver", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "📈 *Estadísticas*\n\n"
        "Selecciona una opción:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def top_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra los productos más vendidos"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.name, SUM(s.sales) as total_sales, SUM(s.price) as total_revenue
        FROM soldProduct s
        JOIN product p ON s.product_id = p.id
        WHERE s.sold_at >= datetime('now', '-30 days')
        GROUP BY p.id
        ORDER BY total_sales DESC
        LIMIT 10
    """)
    products = cursor.fetchall()
    conn.close()
    
    if not products:
        text = "📊 *No hay datos de ventas en los últimos 30 días*"
    else:
        text = "📊 *Top 10 productos más vendidos (últimos 30 días)*\n\n"
        for i, product in enumerate(products, 1):
            text += f"{i}. *{product['name']}*\n"
            text += f"   📦 Ventas: {product['total_sales']} unidades\n"
            text += f"   💰 Ingresos: {format_currency(product['total_revenue'])}\n\n"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_estadisticas")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def repairs_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra estadísticas de reparaciones"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Estadísticas de reparaciones
    cursor.execute("""
        SELECT 
            repair_status,
            COUNT(*) as count,
            SUM(CASE WHEN pay = 1 THEN price ELSE 0 END) as total_paid
        FROM device
        WHERE deleted_at IS NULL
        GROUP BY repair_status
    """)
    stats = cursor.fetchall()
    
    cursor.execute("SELECT COUNT(*) FROM device WHERE deleted_at IS NULL")
    total = cursor.fetchone()[0]
    
    conn.close()
    
    text = "🔧 *Estadísticas de Reparaciones*\n\n"
    text += f"📊 *Total de reparaciones:* {total}\n\n"
    
    status_names = {
        'En Revisión': '🔍 En Revisión',
        'Reparado': '✅ Reparado',
        'Sin Solución': '❌ Sin Solución'
    }
    
    for stat in stats:
        status = status_names.get(stat['repair_status'], stat['repair_status'])
        percentage = (stat['count'] / total * 100) if total > 0 else 0
        text += f"{status}: {stat['count']} ({percentage:.1f}%)\n"
        if stat['repair_status'] == 'Reparado':
            text += f"   💰 Pagado: {format_currency(stat['total_paid'])}\n"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_estadisticas")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def total_income(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra ingresos totales"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Ingresos por ventas
    cursor.execute("SELECT SUM(price) as total FROM soldProduct")
    sales_income = cursor.fetchone()['total'] or 0
    
    # Ingresos por reparaciones pagadas
    cursor.execute("SELECT SUM(price) as total FROM device WHERE pay = 1 AND repair_status = 'Reparado'")
    repairs_income = cursor.fetchone()['total'] or 0
    
    total = sales_income + repairs_income
    
    conn.close()
    
    text = "💰 *Ingresos Totales*\n\n"
    text += f"🛍️ *Ventas:* {format_currency(sales_income)}\n"
    text += f"🔧 *Reparaciones:* {format_currency(repairs_income)}\n"
    text += f"📊 *Total:* {format_currency(total)}"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_estadisticas")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def daily_sales(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra ventas del día"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            COUNT(*) as total_sales,
            SUM(sales) as total_units,
            SUM(price) as total_revenue
        FROM soldProduct
        WHERE DATE(sold_at) = DATE('now')
    """)
    stats = cursor.fetchone()
    conn.close()
    
    text = "💰 *Ventas del día*\n\n"
    text += f"📊 *Total ventas:* {stats['total_sales'] or 0}\n"
    text += f"📦 *Unidades vendidas:* {stats['total_units'] or 0}\n"
    text += f"💵 *Ingresos:* {format_currency(stats['total_revenue'] or 0)}"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_ventas")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def monthly_sales(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra ventas del mes"""
    query = update.callback_query
    await query.answer()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            COUNT(*) as total_sales,
            SUM(sales) as total_units,
            SUM(price) as total_revenue
        FROM soldProduct
        WHERE strftime('%Y-%m', sold_at) = strftime('%Y-%m', 'now')
    """)
    stats = cursor.fetchone()
    conn.close()
    
    text = "💰 *Ventas del mes*\n\n"
    text += f"📊 *Total ventas:* {stats['total_sales'] or 0}\n"
    text += f"📦 *Unidades vendidas:* {stats['total_units'] or 0}\n"
    text += f"💵 *Ingresos:* {format_currency(stats['total_revenue'] or 0)}"
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="menu_ventas")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        text,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def test_printer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prueba la impresora"""
    query = update.callback_query
    await query.answer()
    
    # Crear ticket de prueba
    test_operaciones = [
        {"nombre": "EstablecerAlineacion", "argumentos": [1]},
        {"nombre": "TextoGrande", "argumentos": []},
        {"nombre": "Negrita", "argumentos": [True]},
        {"nombre": "EscribirTexto", "argumentos": ["PRUEBA DE IMPRESIÓN"]},
        {"nombre": "Negrita", "argumentos": [False]},
        {"nombre": "TextoNormal", "argumentos": []},
        {"nombre": "Feed", "argumentos": [2]},
        {"nombre": "EstablecerAlineacion", "argumentos": [0]},
        {"nombre": "EscribirTexto", "argumentos": ["Este es un ticket de prueba"]},
        {"nombre": "EscribirTexto", "argumentos": [f"Fecha: {datetime.now(ZONA_HORARIA).strftime('%d/%m/%Y %H:%M')}"]},
        {"nombre": "Feed", "argumentos": [2]},
        {"nombre": "EscribirTexto", "argumentos": ["Si ves este mensaje, la impresora funciona correctamente"]},
        {"nombre": "Feed", "argumentos": [2]}
    ]
    
    success, message = enviar_a_impresora(test_operaciones)
    
    keyboard = [[InlineKeyboardButton("◀️ Volver", callback_data="back_to_main")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        f"🖨️ *Prueba de Impresora*\n\n{message}",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

# ============ UTILIDADES ============
async def back_to_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Vuelve al menú principal"""
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("📦 Productos", callback_data="menu_productos")],
        [InlineKeyboardButton("🔧 Reparaciones", callback_data="menu_reparaciones")],
        [InlineKeyboardButton("💰 Ventas", callback_data="menu_ventas")],
        [InlineKeyboardButton("📈 Estadísticas", callback_data="menu_estadisticas")],
        [InlineKeyboardButton("🖨️ Probar impresora", callback_data="test_printer")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "🏪 *Sistema de Gestión de Inventario y Reparaciones* 🏪\n\n"
        "Bienvenido al sistema. Selecciona una opción para comenzar:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def update_repair_status_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Inicia la actualización de estado de reparación"""
    query = update.callback_query
    await query.answer()
    
    context.user_data['action'] = 'update_repair_status'
    keyboard = [[InlineKeyboardButton("◀️ Cancelar", callback_data="menu_reparaciones")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "🔧 *Actualizar estado de reparación*\n\n"
        "Envía el ID de la reparación:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def handle_update_repair_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la actualización de estado"""
    if context.user_data.get('action') != 'update_repair_status':
        return
    
    try:
        repair_id = int(update.message.text.strip())
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT repair_status FROM device WHERE id = ? AND deleted_at IS NULL", (repair_id,))
        repair = cursor.fetchone()
        
        if not repair:
            await update.message.reply_text("❌ Reparación no encontrada")
            conn.close()
            return
        
        # Mostrar opciones de estado
        keyboard = [
            [InlineKeyboardButton("✅ Reparado", callback_data=f"set_status_{repair_id}_Reparado")],
            [InlineKeyboardButton("❌ Sin Solución", callback_data=f"set_status_{repair_id}_Sin Solución")],
            [InlineKeyboardButton("🔍 En Revisión", callback_data=f"set_status_{repair_id}_En Revisión")],
            [InlineKeyboardButton("◀️ Cancelar", callback_data="menu_reparaciones")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"🔧 *Reparación ID: {repair_id}*\n"
            f"Estado actual: {repair['repair_status']}\n\n"
            "Selecciona el nuevo estado:",
            parse_mode='Markdown',
            reply_markup=reply_markup
        )
        
        context.user_data.pop('action')
        
    except ValueError:
        await update.message.reply_text("❌ ID inválido. Envía un número válido")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")

async def handle_set_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja la selección de estado"""
    query = update.callback_query
    await query.answer()
    
    try:
        _, repair_id, new_status = query.data.split('_', 2)
        repair_id = int(repair_id)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Verificar si se puede cambiar el estado
        if new_status == 'Reparado':
            cursor.execute("SELECT price, price_pay FROM device WHERE id = ?", (repair_id,))
            device = cursor.fetchone()
            
            if device and (not device['price_pay'] or device['price_pay'] < device['price']):
                await query.edit_message_text(
                    "⚠️ *Advertencia*\n\n"
                    "No se puede marcar como reparado sin registrar el pago.\n"
                    "Primero registra el pago usando la opción correspondiente.",
                    parse_mode='Markdown'
                )
                conn.close()
                return
        
        # Actualizar estado
        cursor.execute("""
            UPDATE device 
            SET repair_status = ?, 
                exit_date = CASE WHEN ? IN ('Reparado', 'Sin Solución') 
                                THEN CURRENT_TIMESTAMP ELSE exit_date END
            WHERE id = ?
        """, (new_status, new_status, repair_id))
        
        conn.commit()
        conn.close()
        
        await query.edit_message_text(
            f"✅ *Estado actualizado!*\n\n"
            f"🆔 *ID:* {repair_id}\n"
            f"🔧 *Nuevo estado:* {new_status}",
            parse_mode='Markdown'
        )
        
    except Exception as e:
        await query.edit_message_text(f"❌ Error: {e}")

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja errores globales"""
    logger.error(f"Error: {context.error}")
    if update and update.effective_message:
        await update.effective_message.reply_text("❌ Ocurrió un error. Por favor intenta más tarde.")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Maneja mensajes de texto según el estado actual"""
    
    # IMPORTANTE: Verificar si hay una conversación activa
    if context.user_data.get('conversation_active'):
        # Si hay conversación activa, no procesar aquí
        return
    
    user_id = update.effective_user.id
    
    # Manejar acciones específicas
    if context.user_data.get('action') == 'update_stock':
        await handle_update_stock(update, context)
    elif context.user_data.get('action') == 'add_sale_item':
        await handle_add_sale_item(update, context)
    elif context.user_data.get('action') == 'finish_sale':
        await handle_finish_sale(update, context)
    elif context.user_data.get('action') == 'print_repair_ticket':
        await handle_print_repair_ticket(update, context)
    elif context.user_data.get('action') == 'register_payment':
        await handle_register_payment(update, context)
    elif context.user_data.get('action') == 'update_repair_status':
        await handle_update_repair_status(update, context)
    else:
        await update.message.reply_text("❌ Comando no reconocido. Usa /start para ver las opciones disponibles")
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancela la conversación actual"""
    context.user_data.clear()
    await update.message.reply_text(
        "❌ Operación cancelada.\n"
        "Usa /start para volver al menú principal."
    )
    return ConversationHandler.END

# ============ MAIN ============
def main():
    """Función principal"""
    print("🏪 Iniciando Sistema de Gestión de Inventario y Reparaciones...")
    print(f"🖨️ Servicio de impresión: {PRINTER_URL}")
    
    # Inicializar base de datos
    init_database()
    print("✅ Base de datos inicializada")
    
    try:
        application = Application.builder().token(TOKEN).build()
        
        # Conversation handler para agregar producto
        add_product_conv = ConversationHandler(
            entry_points=[CallbackQueryHandler(add_product_start, pattern="^add_product$")],
            states={
                ADD_PRODUCT_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_product_name)],
                ADD_PRODUCT_CATEGORY: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_product_category)],
                ADD_PRODUCT_STOCK: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_product_stock)],
                ADD_PRODUCT_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_product_price)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
            per_message=False,
            per_chat=True,
        )
        
        # Conversation handler para agregar reparación
        add_repair_conv = ConversationHandler(
            entry_points=[CallbackQueryHandler(add_repair_start, pattern="^add_repair$")],
            states={
                ADD_REPAIR_CLIENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_client)],
                ADD_REPAIR_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_phone)],
                ADD_REPAIR_DEVICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_device)],
                ADD_REPAIR_MODEL: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_model)],
                ADD_REPAIR_IMEI: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_imei)],
                ADD_REPAIR_FAULTS: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_faults)],
                ADD_REPAIR_DETAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_detail)],
                ADD_REPAIR_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_repair_price)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
            per_message=False,
            per_chat=True,
        )
        
        # Handlers de comandos
        application.add_handler(CommandHandler("start", require_auth(start)))
        application.add_handler(CommandHandler("skip", lambda u, c: None))
        application.add_handler(CommandHandler("cancel", cancel))
        # Handlers de usuarios
        application.add_handler(CommandHandler("adduser", add_user))
        application.add_handler(CommandHandler("listusers", list_users))
        application.add_handler(CommandHandler("removeuser", remove_user))
        
        # Agregar conversation handlers
        application.add_handler(add_product_conv)
        application.add_handler(add_repair_conv)
        
        # Handlers de callbacks (menús)
        application.add_handler(CallbackQueryHandler(menu_productos, pattern="^menu_productos$"))
        application.add_handler(CallbackQueryHandler(menu_reparaciones, pattern="^menu_reparaciones$"))
        application.add_handler(CallbackQueryHandler(menu_ventas, pattern="^menu_ventas$"))
        application.add_handler(CallbackQueryHandler(menu_estadisticas, pattern="^menu_estadisticas$"))
        application.add_handler(CallbackQueryHandler(back_to_main, pattern="^back_to_main$"))
        application.add_handler(CallbackQueryHandler(test_printer, pattern="^test_printer$"))
        
        # Productos
        application.add_handler(CallbackQueryHandler(list_products, pattern="^list_products$"))
        application.add_handler(CallbackQueryHandler(update_stock_start, pattern="^update_stock$"))
        
        # Reparaciones
        application.add_handler(CallbackQueryHandler(list_repairs, pattern="^list_repairs$"))
        application.add_handler(CallbackQueryHandler(update_repair_status_start, pattern="^update_repair_status$"))
        application.add_handler(CallbackQueryHandler(print_repair_ticket_start, pattern="^print_repair_ticket$"))
        application.add_handler(CallbackQueryHandler(register_payment_start, pattern="^register_payment$"))
        application.add_handler(CallbackQueryHandler(handle_set_status, pattern="^set_status_"))
        
        # Ventas
        application.add_handler(CallbackQueryHandler(register_sale_start, pattern="^register_sale$"))
        application.add_handler(CallbackQueryHandler(add_sale_item, pattern="^add_sale_item$"))
        application.add_handler(CallbackQueryHandler(finish_sale, pattern="^finish_sale$"))
        application.add_handler(CallbackQueryHandler(daily_sales, pattern="^daily_sales$"))
        application.add_handler(CallbackQueryHandler(monthly_sales, pattern="^monthly_sales$"))
        
        # Estadísticas
        application.add_handler(CallbackQueryHandler(top_products, pattern="^top_products$"))
        application.add_handler(CallbackQueryHandler(total_income, pattern="^total_income$"))
        application.add_handler(CallbackQueryHandler(repairs_stats, pattern="^repairs_stats$"))
        
        # Handlers de texto (para otras acciones)
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
        
        application.add_error_handler(error_handler)
        
        print("✅ Bot iniciado correctamente")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
        
    except Exception as e:
        print(f"❌ Error: {e}")

if __name__ == '__main__':
    main()