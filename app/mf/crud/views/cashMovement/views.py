## Movimientos de caja: multisede. CashMovement ya se crea con sede desde el
## módulo de Ventas (_cash_movement); aquí falta que el listado la respete.
## Ver mf/crud/sede_utils.py.
import logging
from datetime import date

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView

from mf.crud.functions import getCompanyData, get_events_today, get_q_events_today, getMonthName
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import CashMovement
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id
from mf.crud.view_utils import (
    ActionError, RequirePermissionsMixin, to_int as _to_int, get_rate as _get_rate, get_rates_by_sede,
)

logger = logging.getLogger(__name__)


class CashMovementView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'cashMovement/list.html'
    permission_required = 'view_cashmovement'

    ACTIONS = {
        'searchdata': ('_search_data', None),
        'delete': ('_delete', ['change_cashmovement']),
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
            logger.warning('IntegrityError en CashMovementView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en CashMovementView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = CashMovement.objects.select_related('method_pay', 'user')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        start = request.POST.get('start')
        end = request.POST.get('end')
        queryset = self._sede_scoped(request)
        if start:
            queryset = queryset.filter(date_time__date__gte=start)
        if end:
            queryset = queryset.filter(date_time__date__lte=end)

        movements = list(queryset)
        # Puede abarcar varias sedes (superusuario en "todas las sedes"): cada
        # una muestra SU PROPIA tasa si tiene una fijada, o la global.
        global_rate = _get_rate()
        overrides = get_rates_by_sede({m.sede_id for m in movements})

        data = []
        for m in movements:
            rate = overrides.get(m.sede_id, global_rate)
            item = m.toJSON()
            item['dl'] = float(rate)
            hora_local = timezone.localtime(m.date_time)
            item['date_time'] = hora_local.strftime('%d-%m-%Y %I:%M %p')
            data.append(item)
        return data

    def _delete(self, request):
        mov_id = _to_int(request.POST.get('id'), 'Movimiento')
        with transaction.atomic():
            try:
                mov = (CashMovement.objects.select_for_update()
                       .get(pk=mov_id, sede_id__in=allowed_sede_ids(request.user)))
            except CashMovement.DoesNotExist:
                raise ActionError('El movimiento no existe o usted no tiene acceso a su sede.')
            mov.status = 0
            mov.save(update_fields=['status'])
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Listado de Movimientos de Caja'
        context['month'] = date.today().month
        context['monthName'] = getMonthName(int(date.today().month))
        context['year'] = date.today().year
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context
