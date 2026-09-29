## Presupuestos: multisede. Budget ya se crea con sede desde el módulo de
## Ventas (_add_budget); aquí falta que el listado, el borrado y el PDF la
## respeten. Ver mf/crud/sede_utils.py.
import logging
import os
from datetime import date

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.loader import get_template
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView
from xhtml2pdf import pisa

from mf.crud.functions import getCompanyData, get_dollar, get_events_today, get_q_events_today, getStaticUrl
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import Budget
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id
from mf.crud.view_utils import ActionError, RequirePermissionsMixin, safe_pdf_link_callback, to_int as _to_int

logger = logging.getLogger(__name__)


class BudgetListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'budget/list.html'
    permission_required = 'view_sale'

    ACTIONS = {
        'searchdata': ('_search_data', None),
        'delete': ('_delete', ['delete_budget']),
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
            logger.warning('IntegrityError en BudgetListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en BudgetListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = Budget.objects.select_related('client')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        return [b.toJSON() for b in self._sede_scoped(request)]

    def _delete(self, request):
        budget_id = _to_int(request.POST.get('id'), 'Presupuesto')
        with transaction.atomic():
            try:
                budget = (Budget.objects.select_for_update()
                          .get(pk=budget_id, sede_id__in=allowed_sede_ids(request.user)))
            except Budget.DoesNotExist:
                raise ActionError('El presupuesto no existe o usted no tiene acceso a su sede.')
            budget.delete()
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Listado de presupuestos'
        context['create_url'] = reverse_lazy('crud:sale_create')
        context['dl'] = get_dollar()
        context['list_url'] = reverse_lazy('crud:budget_list')
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context


class BudgetInvoicePdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    permission_required = 'view_sale'

    def link_callback(self, uri, rel):
        return safe_pdf_link_callback(uri)

    def get(self, request, *args, **kwargs):
        try:
            budget = Budget.objects.select_related('client', 'sede').get(
                pk=self.kwargs['s'], sede_id__in=allowed_sede_ids(request.user),
            )
            template = get_template('budget/budget.html')
            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco; una URL absoluta con el Host de la petición no la
            # reconoce safe_pdf_link_callback (y con ALLOWED_HOSTS=['*'] sería SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))
            context = {
                'sale': budget,
                'comp': getCompanyData(),
                'url': getStaticUrl(),
                'icon': logo_uri if logo_ok else '',
            }
            html = template.render(context)
            response = HttpResponse(content_type='application/pdf')
            status = pisa.CreatePDF(html, dest=response, link_callback=self.link_callback)
            if status.err:
                raise RuntimeError('xhtml2pdf reportó errores al generar el PDF.')
            return response
        except Budget.DoesNotExist:
            logger.warning('Intento de imprimir un presupuesto inexistente o de otra sede (id=%s)', self.kwargs.get('s'))
        except Exception:
            logger.exception('Error generando el PDF de presupuesto')
        return HttpResponseRedirect(reverse_lazy('crud:budget_list'))
