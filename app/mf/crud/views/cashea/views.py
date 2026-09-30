## Cuentas por Cobrar Cashea: multisede (vía CuentaPorCobrarCashea.venta.sede,
## no hay un FK directo a Sede en este módulo). Una cuenta se crea
## automáticamente al facturar con Cashea (ver sale/views.py _add_sale /
## _cashea_payment); acá solo se listan, filtran y concilian en lotes.
## Ver mf/crud/sede_utils.py.
import logging
from datetime import date
from decimal import Decimal

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView

from mf.crud.functions import getCompanyData, get_events_today, get_q_events_today
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import ConciliacionCashea, CuentaPorCobrarCashea, Method_pay
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id
from mf.crud.view_utils import (
    ActionError, RequirePermissionsMixin,
    clean as _clean, to_int as _to_int, to_decimal as _to_decimal, get_rate as _get_rate,
)

logger = logging.getLogger(__name__)

NOT_FOUND_MESSAGE = 'La cuenta no existe, no está pendiente, o usted no tiene acceso a su sede.'


class CasheaListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'cashea/list.html'
    permission_required = 'view_cuentaporcobrarcashea'

    ACTIONS = {
        'searchdata': ('_search_data', None),
        'resumen': ('_resumen', None),
        'searchconciliaciones': ('_search_conciliaciones', None),
        'detalleconciliacion': ('_detalle_conciliacion', None),
        # Cashea es UNA sola cuenta compartida por todas las sedes: conciliar
        # siempre opera sobre TODAS las sedes permitidas, sin importar cuál
        # esté seleccionada en el header (a diferencia de 'searchdata', que sí
        # respeta esa sede).
        'pendientesconciliar': ('_pendientes_conciliar', ['add_conciliacioncashea']),
        'conciliar': ('_conciliar', ['add_conciliacioncashea']),
        'anular': ('_anular_conciliacion', ['anular_conciliacion_cashea']),
    }

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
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
        except ActionError as e:
            data = {'error': str(e)}
        except PermissionDenied as e:
            data = {'error': str(e) or 'Disculpe, usted no tiene permisos para ejecutar esta acción.'}
        except IntegrityError:
            logger.warning('IntegrityError en CasheaListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en CasheaListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = CuentaPorCobrarCashea.objects.select_related('venta__client', 'venta__sede', 'conciliacion')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(venta__sede_id=sede_id)
        return queryset.filter(venta__sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        # La búsqueda por ID de transacción/factura la hace el buscador nativo
        # de DataTables sobre lo ya cargado (mismo patrón que el resto de
        # listados: fecha/estatus se filtran en el servidor, el texto libre no).
        p = request.POST
        estatus = _clean(p.get('estatus')) or 'pendiente'
        queryset = self._sede_scoped(request)
        if estatus != 'todos':
            queryset = queryset.filter(estatus=estatus)
        start = p.get('start')
        end = p.get('end')
        if start:
            queryset = queryset.filter(fecha_venta__gte=start)
        if end:
            queryset = queryset.filter(fecha_venta__lte=end)
        return [c.toJSON() for c in queryset.order_by('-id')]

    def _resumen(self, request):
        pendientes = self._sede_scoped(request).filter(estatus='pendiente')
        total_pendiente = pendientes.aggregate(total=Sum('monto_financiado'))['total'] or 0

        p = request.POST
        conciliados = self._sede_scoped(request).filter(estatus='conciliado')
        start, end = p.get('start'), p.get('end')
        if start:
            conciliados = conciliados.filter(conciliacion__fecha_deposito__gte=start)
        if end:
            conciliados = conciliados.filter(conciliacion__fecha_deposito__lte=end)
        total_conciliado = conciliados.aggregate(total=Sum('monto_financiado'))['total'] or 0

        return {
            'total_pendiente': float(total_pendiente),
            'cantidad_pendiente': pendientes.count(),
            'total_conciliado_periodo': float(total_conciliado),
        }

    def _search_conciliaciones(self, request):
        queryset = ConciliacionCashea.objects.select_related('metodo_pago', 'usuario')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            queryset = queryset.filter(cuentas__venta__sede_id=sede_id)
        else:
            queryset = queryset.filter(cuentas__venta__sede_id__in=allowed_sede_ids(request.user))
        return [c.toJSON() for c in queryset.distinct().order_by('-id')]

    def _detalle_conciliacion(self, request):
        # Igual que al conciliar: se ve el lote COMPLETO (todas las sedes
        # permitidas), no solo la sede activa, porque un lote puede mezclarlas.
        conciliacion_id = _to_int(request.POST.get('id'), 'Conciliación')
        cuentas = (CuentaPorCobrarCashea.objects
                   .select_related('venta__client', 'venta__sede')
                   .filter(conciliacion_id=conciliacion_id, venta__sede_id__in=allowed_sede_ids(request.user)))
        if not cuentas.exists():
            raise ActionError(NOT_FOUND_MESSAGE)
        return [c.toJSON() for c in cuentas]

    def _pendientes_conciliar(self, request):
        """Todas las pendientes de TODAS las sedes permitidas, ignorando la
        sede activa: Cashea es una sola cuenta compartida, así que un lote
        liberado puede (y suele) incluir montos de más de una sede a la vez."""
        queryset = (CuentaPorCobrarCashea.objects
                    .select_related('venta__client', 'venta__sede')
                    .filter(estatus='pendiente', venta__sede_id__in=allowed_sede_ids(request.user)))
        return [c.toJSON() for c in queryset.order_by('-id')]

    def _lock_pendientes(self, request, ids):
        """
        Bloquea TODAS las sedes permitidas (nunca solo la sede activa: ver
        _pendientes_conciliar) y SIN 'select_related' hacia 'conciliacion' —
        un JOIN hacia el lado nullable de una FK (que select_related produce
        como LEFT JOIN) no se puede combinar con SELECT FOR UPDATE en
        PostgreSQL.
        """
        queryset = (CuentaPorCobrarCashea.objects
                    .select_for_update()
                    .filter(pk__in=ids, estatus='pendiente', venta__sede_id__in=allowed_sede_ids(request.user)))
        cuentas = list(queryset)
        if len(cuentas) != len(set(ids)):
            raise ActionError(
                'Alguna de las cuentas seleccionadas ya no está pendiente, no existe, o usted no tiene '
                'acceso a su sede. Actualice la lista e intente de nuevo.'
            )
        return cuentas

    def _conciliar(self, request):
        p = request.POST
        ids = [_to_int(i, 'Cuenta') for i in (p.getlist('cuentas') or p.getlist('cuentas[]'))]
        if not ids:
            raise ActionError('Debe seleccionar al menos una cuenta.')

        fecha_deposito = _clean(p.get('fecha_deposito'))
        if not fecha_deposito:
            raise ActionError('Debe indicar la fecha de depósito.')
        try:
            method = Method_pay.objects.get(pk=_to_int(p.get('metodo_pago'), 'Método de pago'))
        except Method_pay.DoesNotExist:
            raise ActionError('Método de pago inválido.')
        if method.es_cashea:
            raise ActionError('El método de pago de la liquidación no puede ser el propio Cashea.')

        moneda = _clean(p.get('moneda')) or '$'
        if moneda not in ('$', 'Bs'):
            raise ActionError('Moneda inválida.')
        monto_recibido = _to_decimal(p.get('monto_recibido'), 'Monto recibido', min_value=Decimal('0.01'))
        confirm_exceso = _clean(p.get('confirm_exceso')) == '1'

        if moneda == 'Bs':
            tasa = _to_decimal(p.get('tasa_cambio'), 'Tasa de cambio', min_value=Decimal('0.01'))
            monto_recibido_usd = (monto_recibido / tasa).quantize(Decimal('0.01'))
            monto_recibido_bs = monto_recibido
        else:
            tasa = _get_rate()
            monto_recibido_usd = monto_recibido
            monto_recibido_bs = (monto_recibido * tasa).quantize(Decimal('0.01'))

        with transaction.atomic():
            cuentas = self._lock_pendientes(request, ids)
            # Recalculado en el servidor: nunca se confía en el total que ya
            # sumó el JS en el navegador.
            total_seleccionado = sum((c.monto_financiado for c in cuentas), Decimal('0'))

            if monto_recibido_usd > total_seleccionado and not confirm_exceso:
                raise ActionError(
                    f'El monto recibido ({monto_recibido_usd:.2f} $) es MAYOR que el total seleccionado '
                    f'({total_seleccionado:.2f} $). Si esto es correcto, confirme para continuar.'
                )

            comision = (total_seleccionado - monto_recibido_usd).quantize(Decimal('0.01'))
            porcentaje = ((comision / total_seleccionado) * 100).quantize(Decimal('0.01')) \
                if total_seleccionado > 0 else Decimal('0.00')

            conciliacion = ConciliacionCashea.objects.create(
                fecha_deposito=fecha_deposito,
                monto_total_seleccionado=total_seleccionado,
                moneda=moneda,
                tasa_cambio=tasa,
                monto_recibido=monto_recibido,
                monto_recibido_usd=monto_recibido_usd,
                monto_recibido_bs=monto_recibido_bs,
                comision=comision,
                porcentaje_comision=porcentaje,
                metodo_pago=method,
                referencia=_clean(p.get('referencia')),
                observaciones=_clean(p.get('observaciones')),
                usuario=request.user,
            )
            for cuenta in cuentas:
                cuenta.estatus = 'conciliado'
                cuenta.conciliacion = conciliacion
                cuenta.save(update_fields=['estatus', 'conciliacion'])

        return {'id': conciliacion.id}

    def _anular_conciliacion(self, request):
        conciliacion_id = _to_int(request.POST.get('id'), 'Conciliación')
        with transaction.atomic():
            try:
                conciliacion = ConciliacionCashea.objects.select_for_update().get(pk=conciliacion_id)
            except ConciliacionCashea.DoesNotExist:
                raise ActionError('La conciliación no existe.')
            if conciliacion.estatus == 'anulada':
                raise ActionError('Esta conciliación ya fue anulada.')
            conciliacion.estatus = 'anulada'
            conciliacion.save(update_fields=['estatus'])
            (CuentaPorCobrarCashea.objects
             .filter(conciliacion=conciliacion)
             .update(estatus='pendiente', conciliacion=None))
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Cuentas por Cobrar Cashea'
        # El método de liquidación no puede ser el propio Cashea.
        context['methods'] = [m.toJSON() for m in Method_pay.objects.exclude(pk=1).exclude(es_cashea=True)]
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context
