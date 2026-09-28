## Productos de venta: catálogo compartido (Product) + precio/costo/stock por sede (ProductSede)
import logging
import os
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.loader import get_template
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView
from xhtml2pdf import pisa

from mf.crud.forms import CategoryForm, ProductForm, ProductSedeForm, ProductUpForm, TypeProductForm
from mf.crud.functions import (
    ValidatePermissions, get_dollar, getCompanyData, get_events_today, get_q_events_today,
)
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import Category, Dolar, Product, ProductSede, Sede, Type_product
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id, resolve_write_sede_id

logger = logging.getLogger(__name__)

CENT = Decimal('0.01')
IVA_FACTOR = Decimal('1.16')
LOW_STOCK_THRESHOLD = Decimal('5')
MAX_AMOUNT = Decimal('999999999999')

NOT_FOUND_MESSAGE = 'El producto ya no existe en esta sede o usted no tiene acceso a él. Actualice la lista.'
CONFLICT_MESSAGE = (
    'Este producto fue modificado por otro usuario mientras usted lo editaba. '
    'Se actualizó la lista: vuelva a abrir el producto e intente de nuevo.'
)


class ActionError(Exception):
    """Error de validación o de negocio con un mensaje seguro para mostrar al usuario."""


class ConcurrencyConflict(ActionError):
    """Otro usuario modificó el registro después de que este usuario lo cargó."""


# ----------------------------------------------------------------------
# Helpers de parseo y cálculo (Decimal en vez de float: es dinero/inventario)
# ----------------------------------------------------------------------
def _clean(value):
    return (value or '').strip()


def _to_int(raw, label):
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ActionError(f'{label}: datos incompletos. Recargue la página e intente de nuevo.')


def _to_decimal(raw, label, min_value=Decimal('0'), places=2):
    raw = _clean(raw)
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


def _calc_prices(price_dl, rate):
    """Devuelve (price_bs, price_sin_iva) a partir del precio en $ y la tasa."""
    price_bs = (price_dl * rate).quantize(CENT, rounding=ROUND_HALF_UP)
    price = (price_bs / IVA_FACTOR).quantize(CENT, rounding=ROUND_HALF_UP)
    return price_bs, price


def _get_rate():
    try:
        return Dolar.objects.get(pk=1).dolar
    except Dolar.DoesNotExist:
        raise ActionError('No hay una tasa del dólar configurada. Regístrela en el panel principal.')


def _form_errors(form):
    parts = []
    for field, errors in form.errors.items():
        label = form.fields[field].label if field in form.fields else None
        text = ' '.join(errors)
        parts.append(f'{label}: {text}' if label else text)
    return ' | '.join(parts)


def _number(value):
    return float(value)


def _quantity(value):
    return int(value) if value == value.to_integral_value() else float(value)


def _serialize_row(ps, show_cost):
    """
    Fila para la tabla/reporte: catálogo + datos de UNA sede.
    'id' es el id de ProductSede (es lo que se edita, incrementa y elimina).
    El costo solo se envía a quien puede verlo: ocultar la columna en el
    navegador no protege el dato, hay que no enviarlo.
    """
    p = ps.product
    return {
        'id': ps.id,
        'product_id': p.id,
        'code': p.code,
        'brand': p.brand,
        'product': p.product,
        'description': p.description or '',
        'category': {'id': p.category_id, 'name': p.category.name},
        'type_product': {'id': p.type_product_id, 'name': p.type_product.name},
        'sede': {'id': ps.sede_id, 'name': ps.sede.name},
        'quantity': _quantity(ps.quantity),
        'cost': _number(ps.cost) if show_cost else None,
        'price_dl': _number(ps.price_dl),
        'price_bs': _number(ps.price_bs),
        'version': ps.version,
        'product_version': p.version,
        'css': 'badge color1 fill-available text-light pointer-1' if ps.quantity < LOW_STOCK_THRESHOLD
               else 'badge color2 fill-available text-light pointer-1',
    }


def _scoped_product_sedes(request):
    """ProductSede activos, limitados a la sede activa (o a las permitidas si es 'todas')."""
    queryset = (ProductSede.objects
                .filter(status=1, product__status=1)
                .select_related('product__category', 'product__type_product', 'sede'))
    sede_id = get_active_sede_id(request)
    if sede_id is not None:
        return queryset.filter(sede_id=sede_id), sede_id
    return queryset.filter(sede_id__in=allowed_sede_ids(request.user)), None


class ProductListView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    template_name = 'product/list.html'
    permission_required = 'view_product'

    # acción -> (método, permisos requeridos). Cualquier acción que no esté
    # aquí se rechaza; ninguna acción de escritura queda sin validar permisos.
    ACTIONS = {
        'searchdata': ('_search', None),  # el acceso a la vista ya exige 'view_product'
        'add': ('_add', ['add_product']),
        'addCategory': ('_add_category', ['add_category']),
        'addType': ('_add_type', ['add_type_product']),
        'edit': ('_edit', ['change_product']),
        'IncreaseProduct': ('_increase', ['change_product']),
        'delete': ('_delete', ['delete_product']),
    }

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        # NOTA: csrf_exempt sigue pendiente de resolver junto con el token
        # CSRF del JS global (tema acordado para después).
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        try:
            action = request.POST.get('action', '')
            if action not in self.ACTIONS:
                raise ActionError('Acción no válida.')
            method_name, perms = self.ACTIONS[action]
            if perms:
                self._require_permissions(perms)
            data = getattr(self, method_name)(request)
        except ConcurrencyConflict as e:
            data = {'error': str(e), 'conflict': True}
        except ActionError as e:
            data = {'error': str(e)}
        except PermissionDenied as e:
            data = {'error': str(e) or 'Disculpe, usted no tiene permisos para ejecutar esta acción.'}
        except IntegrityError:
            logger.warning('IntegrityError en ProductListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            # Se registra el detalle en el servidor y al usuario se le da un
            # mensaje genérico (str(e) podía exponer nombres de tablas/campos).
            logger.exception('Error inesperado en ProductListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    # Permisos
    # ------------------------------------------------------------------
    def _require_permissions(self, perms):
        user = self.request.user
        if user.is_superuser:
            return
        group = user.groups.first()
        # Sin grupo no hay permisos que validar (antes esto podía romper con AttributeError).
        if not group or not ValidatePermissions(perms, group):
            raise ActionError('Disculpe, usted no tiene permisos para ejecutar esta acción.')

    # ------------------------------------------------------------------
    # Acciones
    # ------------------------------------------------------------------
    def _search(self, request):
        queryset, _ = _scoped_product_sedes(request)
        show_cost = request.user.is_superuser
        return [_serialize_row(ps, show_cost) for ps in queryset.order_by('id')]

    def _catalog_payload(self, request):
        p = request.POST
        return {
            'code': _clean(p.get('code')).upper(),
            'category': p.get('category'),
            'type_product': p.get('type_product'),
            'product': _clean(p.get('product')).upper(),
            'brand': _clean(p.get('brand')).upper(),
            'description': _clean(p.get('description')),
        }

    def _add(self, request):
        p = request.POST
        sede_id = resolve_write_sede_id(request, p.get('sede'))
        catalog = self._catalog_payload(request)
        cost = _to_decimal(p.get('cost'), 'Costo')
        price_dl = _to_decimal(p.get('price_dl'), 'Precio de venta ($)')
        quantity = _to_decimal(p.get('quantity'), 'Cantidad', places=3)
        price_bs, price = _calc_prices(price_dl, _get_rate())

        message = None
        with transaction.atomic():
            product = Product.objects.filter(code=catalog['code'], status=1).first()
            if product is None:
                form = ProductForm(catalog)
                if not form.is_valid():
                    raise ActionError(_form_errors(form))
                product = Product.objects.create(**form.cleaned_data)
            else:
                # El código ya existe en el catálogo: se reutiliza el producto
                # (no se duplica) y solo se habilita en esta sede.
                message = ('Ese código ya existía en el catálogo: el producto se agregó a la sede '
                           'con sus datos actuales (nombre, marca y categoría no se modificaron).')

            values = {'cost': cost, 'price_dl': price_dl, 'price_bs': price_bs,
                      'price': price, 'quantity': quantity, 'status': 1}
            ps = ProductSede.objects.select_for_update().filter(product=product, sede_id=sede_id).first()
            if ps is not None and ps.status == 1:
                raise ActionError('Este producto ya está registrado en la sede seleccionada.')
            if ps is not None:  # estaba eliminado en esta sede: se reactiva
                for field, value in values.items():
                    setattr(ps, field, value)
                ps.version += 1
                ps.save()
            else:
                ProductSede.objects.create(product=product, sede_id=sede_id, **values)
        return {'message': message} if message else {}

    def _add_named(self, request, model, label):
        name = _clean(request.POST.get('name')).upper()
        if not name:
            raise ActionError('El nombre es obligatorio.')
        if len(name) > 150:
            raise ActionError('El nombre no puede superar los 150 caracteres.')
        if model.objects.filter(name__iexact=name).exists():
            raise ActionError(f'Ya existe {label} con ese nombre.')
        model.objects.create(name=name)
        return {}

    def _add_category(self, request):
        return self._add_named(request, Category, 'una categoría')

    def _add_type(self, request):
        return self._add_named(request, Type_product, 'un tipo de producto')

    def _lock_product_sede(self, request, ps_id):
        """Bloquea la fila (SELECT ... FOR UPDATE) verificando que sea de una sede permitida. Requiere atomic()."""
        try:
            return (ProductSede.objects
                    .select_for_update(of=('self',))
                    .get(pk=ps_id, status=1, product__status=1,
                         sede_id__in=allowed_sede_ids(request.user)))
        except ProductSede.DoesNotExist:
            raise ActionError(NOT_FOUND_MESSAGE)

    def _edit(self, request):
        """
        Edición con control de concurrencia:
        - Bloqueo de fila (select_for_update): dos ediciones no se pisan a mitad de camino.
        - Bloqueo optimista (version): si otro usuario guardó primero, se rechaza en vez de sobrescribir.
        - El inventario se ajusta de forma RELATIVA (lo que el usuario cambió respecto a lo que veía),
          así una venta o un incremento que ocurrió mientras editaba no se pierde.
        - Datos del catálogo y costo: solo superusuario (afectan a otras sedes / son sensibles).
        """
        p = request.POST
        is_super = request.user.is_superuser
        ps_id = _to_int(p.get('id'), 'Producto')
        version = _to_int(p.get('version'), 'Versión')
        product_version = _to_int(p.get('product_version'), 'Versión del catálogo') if is_super else None
        price_dl = _to_decimal(p.get('price_dl'), 'Precio de venta ($)')
        new_qty = _to_decimal(p.get('quantity'), 'Cantidad', places=3)
        seen_qty = _to_decimal(p.get('quantity_seen'), 'Cantidad', places=3)
        cost = _to_decimal(p.get('cost'), 'Costo') if is_super else None
        price_bs, price = _calc_prices(price_dl, _get_rate())

        with transaction.atomic():
            ps = self._lock_product_sede(request, ps_id)
            if ps.version != version:
                raise ConcurrencyConflict(CONFLICT_MESSAGE)

            if is_super:
                # Orden de bloqueo fijo (ProductSede -> Product) para evitar interbloqueos.
                product = Product.objects.select_for_update().get(pk=ps.product_id)
                if product.version != product_version:
                    raise ConcurrencyConflict(CONFLICT_MESSAGE)
                form = ProductForm(self._catalog_payload(request), instance=product)
                if not form.is_valid():
                    raise ActionError(_form_errors(form))
                if form.changed_data:
                    # is_valid() ya aplicó los valores validados sobre 'product'.
                    product.version += 1
                    product.save()
                ps.cost = cost

            delta = new_qty - seen_qty
            if delta:
                resulting = ps.quantity + delta
                if resulting < 0:
                    raise ActionError(
                        f'El ajuste dejaría el inventario en negativo (inventario actual: '
                        f'{_quantity(ps.quantity)}). Actualice la lista e intente de nuevo.'
                    )
                ps.quantity = resulting

            ps.price_dl, ps.price_bs, ps.price = price_dl, price_bs, price
            ps.version += 1
            ps.save()
        return {}

    def _increase(self, request):
        ps_id = _to_int(request.POST.get('id'), 'Producto')
        qty = _to_decimal(request.POST.get('quantity'), 'Cantidad a incrementar',
                          min_value=Decimal('0.001'), places=3)
        # UPDATE atómico en la base de datos (quantity = quantity + N): dos
        # incrementos simultáneos se suman ambos, ninguno se pierde.
        updated = (ProductSede.objects
                   .filter(pk=ps_id, status=1, product__status=1,
                           sede_id__in=allowed_sede_ids(request.user))
                   .update(quantity=F('quantity') + qty))
        if not updated:
            raise ActionError(NOT_FOUND_MESSAGE)
        new_quantity = ProductSede.objects.values_list('quantity', flat=True).get(pk=ps_id)
        return {'quantity': _quantity(new_quantity)}

    def _delete(self, request):
        """Quita el producto del inventario de UNA sede. Si ya no queda activo en ninguna, archiva el catálogo."""
        ps_id = _to_int(request.POST.get('id'), 'Producto')
        with transaction.atomic():
            ps = self._lock_product_sede(request, ps_id)
            ps.status = 0
            ps.version += 1
            ps.save(update_fields=['status', 'version'])

            if not ProductSede.objects.filter(product_id=ps.product_id, status=1).exists():
                product = Product.objects.select_for_update().get(pk=ps.product_id)
                # Se incluye el id en el prefijo: con solo 'DELETE-' + código, borrar
                # dos veces un código reutilizado chocaba con la restricción unique.
                product.code = f'DELETE-{product.pk}-{product.code}'[:150]
                product.status = 0
                product.version += 1
                product.save(update_fields=['code', 'status', 'version'])
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Productos'
        context['dl'] = get_dollar()
        context['formProduct'] = ProductForm()
        context['formProductSede'] = ProductSedeForm()  # costo, precio y cantidad (por sede)
        context['formUpProduct'] = ProductUpForm()
        context['formCategory'] = CategoryForm()
        context['formType'] = TypeProductForm()
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context


class InventaryPdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    permission_required = 'view_product'

    @staticmethod
    def _safe_path(root, relative_path):
        root = os.path.realpath(root)
        path = os.path.realpath(os.path.join(root, relative_path))
        if path != root and not path.startswith(root + os.sep):
            raise ValueError('Ruta fuera del directorio permitido.')
        return path

    def link_callback(self, uri, rel):
        """
        Convierte URIs de /media/ y /static/ en rutas del sistema para xhtml2pdf.
        Solo se permiten recursos locales dentro de esos directorios (nada de URLs
        externas ni '../'), para que el PDF no pueda usarse para leer archivos
        arbitrarios ni hacer peticiones a otros servidores.
        """
        if uri.startswith(settings.MEDIA_URL):
            path = self._safe_path(settings.MEDIA_ROOT, uri[len(settings.MEDIA_URL):])
        elif uri.startswith(settings.STATIC_URL):
            relative = uri[len(settings.STATIC_URL):]
            found = finders.find(relative)
            if isinstance(found, (list, tuple)):
                found = found[0] if found else None
            path = found or self._safe_path(settings.STATIC_ROOT, relative)
        else:
            raise ValueError(f'Recurso no permitido en el PDF: {uri}')
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        return path

    def get(self, request, *args, **kwargs):
        try:
            queryset, sede_id = _scoped_product_sedes(request)
            items = list(queryset.order_by('product__category__name', 'product__product', 'sede__name'))
            rows = [_serialize_row(ps, show_cost=False) for ps in items]
            total_inventory = sum((ps.quantity for ps in items), Decimal('0'))

            sede_label = 'Todas las sedes'
            if sede_id is not None:
                sede_label = Sede.objects.filter(pk=sede_id).values_list('name', flat=True).first() or ''

            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco. Antes se armaba una URL absoluta con el Host de la
            # petición: con ALLOWED_HOSTS=['*'] eso permitía que un Host falso hiciera
            # que el servidor descargara URLs arbitrarias (SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))

            today = date.today()
            context = {
                'data': rows,
                'today': today.strftime('%d-%m-%Y'),
                'comp': getCompanyData(),
                'totalInventary': total_inventory,
                'sede_label': sede_label,
                'show_sede': sede_id is None,
                'icon': logo_uri if logo_ok else '',
            }
            html = get_template('product/report.html').render(context)
            response = HttpResponse(content_type='application/pdf')
            filename = f'inventario-{slugify(sede_label) or "sede"}-{today.isoformat()}.pdf'
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            status = pisa.CreatePDF(html, dest=response, link_callback=self.link_callback)
            if status.err:
                raise RuntimeError('xhtml2pdf reportó errores al generar el PDF.')
            return response
        except PermissionDenied as e:
            messages.error(request, str(e) or 'No tiene acceso a este reporte.')
        except Exception:
            logger.exception('Error generando el PDF de inventario')
            messages.error(request, 'No se pudo generar el reporte de inventario. Intente de nuevo.')
        return HttpResponseRedirect(reverse_lazy('crud:products_list'))
