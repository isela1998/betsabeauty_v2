## Margen de ganancias: multisede. Costo/precio/cantidad viven en ProductSede
## (no en Product, que ya no tiene esos campos desde el refactor multisede);
## el módulo expone el costo, así que solo entra quien puede editar productos
## (change_product). Ver mf/crud/sede_utils.py.
import logging
from datetime import date
from decimal import Decimal

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView

from mf.crud.functions import getCompanyData, get_dollar, get_events_today, get_q_events_today
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import ProductSede
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id
from mf.crud.view_utils import ActionError, RequirePermissionsMixin

logger = logging.getLogger(__name__)

LOW_STOCK_THRESHOLD = Decimal('5')


class GainMaginListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'gainMargin/list.html'
    permission_required = 'change_product'

    ACTIONS = {
        'searchdata': ('_search_data', None),  # el acceso a la vista ya exige 'change_product'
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
            logger.warning('IntegrityError en GainMaginListView', exc_info=True)
            data = {'error': 'No se pudo completar la operación. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en GainMaginListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = (ProductSede.objects
                    .filter(status=1, product__status=1, cost__gt=0)
                    .select_related('product__category', 'product__type_product', 'sede'))
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        data = []
        for ps in self._sede_scoped(request).order_by('id'):
            p = ps.product
            gain_unit = ps.price_dl - ps.cost
            item = ps.toJSON()
            item['code'] = p.code
            item['category'] = p.category.toJSON()
            item['type_product'] = p.type_product.toJSON()
            item['brand'] = p.brand
            item['product'] = p.product
            item['description'] = p.description or ''
            item['gainU'] = float(gain_unit)
            item['gain'] = float(gain_unit * ps.quantity)
            item['css'] = ('badge badge-danger fill-available pointer-1' if ps.quantity < LOW_STOCK_THRESHOLD
                            else 'badge badge-success fill-available pointer-1')
            data.append(item)
        return data

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Margen de Ganancias'
        context['dl'] = get_dollar()
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context
