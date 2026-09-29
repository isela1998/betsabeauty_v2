# Utilidades genéricas compartidas entre los módulos de CRUD (Producto,
# Venta, ...). No son específicas de multisede (eso vive en sede_utils.py):
# aquí van el manejo uniforme de errores de negocio y el parseo seguro de
# números que vienen del formulario/POST, para no duplicarlos módulo a
# módulo (y no corregir un bug de seguridad en un lado y olvidarlo en otro).

import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.contrib.staticfiles import finders

from mf.crud.functions import ValidatePermissions
from mf.crud.models import Dolar

MAX_AMOUNT = Decimal('999999999999')


class ActionError(Exception):
    """Error de validación o de negocio con un mensaje seguro para mostrar al usuario."""


class ConcurrencyConflict(ActionError):
    """Otro usuario modificó el registro después de que este usuario lo cargó."""


class RequirePermissionsMixin:
    """
    Para vistas basadas en una tabla ACTIONS de {accion: (metodo, permisos)}
    (ver post() de ProductListView/SaleListView/SaleCreateView): valida que
    el usuario tenga los permisos de Django indicados antes de ejecutar una
    acción de escritura, más allá del permiso general de entrar a la vista.
    """

    def _require_permissions(self, perms):
        if not has_permissions(self.request.user, perms):
            raise ActionError('Disculpe, usted no tiene permisos para ejecutar esta acción.')


def has_permissions(user, perms):
    """
    Versión booleana (no lanza) del mismo chequeo de RequirePermissionsMixin:
    para decidir qué MOSTRAR (columnas, botones, contexto de template), no
    solo para bloquear una acción de escritura.
    """
    if user.is_superuser:
        return True
    group = user.groups.first()
    return bool(group) and ValidatePermissions(perms, group)


def clean(value):
    return (value or '').strip()


def to_int(raw, label):
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ActionError(f'{label}: datos incompletos. Recargue la página e intente de nuevo.')


def to_decimal(raw, label, min_value=Decimal('0'), places=2):
    # 'raw' puede venir de request.POST (siempre string) o de un JSON ya
    # parseado (ej. el carrito armado en JS: json.loads da int/float cuando
    # el número no llevaba comillas). Sin este cast:
    # - un entero (25) rompía con AttributeError ('int' no tiene .strip()).
    # - un cero (0) se colaba como valor "vacío" (0 or '' -> ''), reportando
    #   "no es un número válido" en vez de aceptar el 0 real.
    if isinstance(raw, (int, float, Decimal)):
        raw = str(raw)
    raw = clean(raw)
    if ',' in raw:
        raise ActionError(f'{label}: use punto (.) como separador decimal, no coma (,).')
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ActionError(f'{label}: debe ser un número válido.')
    if not value.is_finite():
        raise ActionError(f'{label}: debe ser un número válido.')
    if value < min_value:
        raise ActionError(f'{label}: no puede ser menor que {min_value}.')
    if value > MAX_AMOUNT:
        raise ActionError(f'{label}: el valor es demasiado grande.')
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def form_errors(form):
    parts = []
    for field, errors in form.errors.items():
        label = form.fields[field].label if field in form.fields else None
        text = ' '.join(errors)
        parts.append(f'{label}: {text}' if label else text)
    return ' | '.join(parts)


def get_rate():
    try:
        return Dolar.objects.get(pk=1).dolar
    except Dolar.DoesNotExist:
        raise ActionError('No hay una tasa del dólar configurada. Regístrela en el panel principal.')


def _safe_disk_path(root, relative_path):
    root = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root, relative_path))
    if path != root and not path.startswith(root + os.sep):
        raise ValueError('Ruta fuera del directorio permitido.')
    return path


def safe_pdf_link_callback(uri):
    """
    Convierte URIs de /media/ y /static/ en rutas de disco para que xhtml2pdf
    pueda incrustar imágenes/estilos en un PDF.

    Solo se permiten recursos LOCALES dentro de esos dos directorios (nunca
    una URL externa ni una ruta con '../' que escape de ellos): si se
    aceptara cualquier URI tal cual, un PDF armado con datos del usuario
    (o un logo/URL manipulados) podría usarse para leer archivos arbitrarios
    del servidor o para hacer que el servidor golpee otros hosts (SSRF).
    """
    if uri.startswith(settings.MEDIA_URL):
        path = _safe_disk_path(settings.MEDIA_ROOT, uri[len(settings.MEDIA_URL):])
    elif uri.startswith(settings.STATIC_URL):
        relative = uri[len(settings.STATIC_URL):]
        found = finders.find(relative)
        if isinstance(found, (list, tuple)):
            found = found[0] if found else None
        path = found or _safe_disk_path(settings.STATIC_ROOT, relative)
    else:
        raise ValueError(f'Recurso no permitido en el PDF: {uri}')
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    return path
