# NUEVO: context processor para multisede.
#
# Inyecta automáticamente en TODOS los templates (sin tener que agregarlo
# a mano en cada vista) la información necesaria para mostrar, en el
# header, el selector de sede o el nombre de la sede activa.
#
# Para activarlo, agrega la ruta de esta función a settings.py, dentro de
# TEMPLATES[0]['OPTIONS']['context_processors']:
#
#   'context_processors': [
#       ...
#       'mf.crud.context_processors.sede_activa',
#   ],
#
# Ajusta 'mf.crud' si guardas este archivo en otra app.

from mf.crud.models import Sede
from mf.crud.view_utils import has_permissions


def sede_activa(request):
    if not request.user.is_authenticated:
        return {}

    user = request.user
    sede_activa_id = request.session.get('sede_id')

    if user.is_superuser:
        sedes_disponibles = Sede.objects.filter(status=1)
        mostrar_selector_sede = True
    else:
        sedes_disponibles = user.get_sedes_permitidas()
        mostrar_selector_sede = sedes_disponibles.count() > 1

    sede_activa_nombre = None
    if sede_activa_id:
        sede_obj = sedes_disponibles.filter(pk=sede_activa_id).first()
        sede_activa_nombre = sede_obj.name if sede_obj else None
    elif not user.is_superuser and sedes_disponibles.count() == 1:
        sede_activa_nombre = sedes_disponibles.first().name

    return {
        'mostrar_selector_sede': mostrar_selector_sede,
        'sedes_disponibles': sedes_disponibles,
        'sede_activa_id': sede_activa_id,
        'sede_activa_nombre': sede_activa_nombre,
        # RBAC para el menú (sidebar.html): un Gestor con estos permisos ve lo
        # mismo que un superusuario en su propia sede; Ventas, sin ellos, no.
        # El servidor sigue siendo quien realmente bloquea cada vista; esto
        # solo evita mostrar un enlace que terminaría en "Acceso Denegado".
        'puede_gestionar_productos': has_permissions(user, ['add_product']),
        'puede_ver_debt': has_permissions(user, ['view_debt']),
        'puede_ver_cashea': has_permissions(user, ['view_cuentaporcobrarcashea']),
    }
