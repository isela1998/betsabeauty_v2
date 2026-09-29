## Cuentas por pagar: multisede. Cada Debt queda anclada a UNA sede (la
## activa de la sesión, o la elegida explícitamente por un superusuario).
## Ver mf/crud/sede_utils.py.
import logging
import os
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.loader import get_template
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView
from xhtml2pdf import pisa

from mf.crud.forms import DebtForm
from mf.crud.functions import (
    getCompanyData, get_events_today, get_q_events_today, getMonthName, getStaticUrl,
)
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import Debt, DetDebt
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id, resolve_write_sede_id
from mf.crud.view_utils import (
    ActionError, RequirePermissionsMixin, safe_pdf_link_callback,
    clean as _clean, to_int as _to_int, to_decimal as _to_decimal, form_errors as _form_errors,
)

logger = logging.getLogger(__name__)

NOT_FOUND_MESSAGE = 'La cuenta no existe o usted no tiene acceso a su sede.'


class DebtListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'debt/list.html'
    permission_required = 'view_debt'

    ACTIONS = {
        'searchdata': ('_search_data', None),
        'searchdata2': ('_search_detail', None),
        'addDebt': ('_add_debt', ['add_debt']),
        'payment': ('_payment', ['change_debt']),
        'increase': ('_increase', ['change_debt']),
        'delete': ('_delete', ['delete_debt']),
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
            logger.warning('IntegrityError en DebtListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en DebtListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = Debt.objects.all()
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        start = request.POST.get('start')
        end = request.POST.get('end')
        queryset = self._sede_scoped(request)
        if start:
            queryset = queryset.filter(last_credit_date__gte=start)
        if end:
            queryset = queryset.filter(last_credit_date__lte=end)
        return [d.toJSON() for d in queryset]

    def _search_detail(self, request):
        debt_id = _to_int(request.POST.get('id'), 'Cuenta')
        if not self._sede_scoped(request).filter(pk=debt_id).exists():
            raise ActionError(NOT_FOUND_MESSAGE)
        return [d.toJSON() for d in DetDebt.objects.filter(debt_id=debt_id).order_by('id')]

    def _add_debt(self, request):
        sede_id = resolve_write_sede_id(request, request.POST.get('sede'))
        form = DebtForm(request.POST)
        if not form.is_valid():
            raise ActionError(_form_errors(form))

        now_local = timezone.localtime(timezone.now())
        # sede/datehour no son campos del form (los asigna la vista); hay que
        # fijarlos en la instancia ANTES de guardar, porque sede es una FK
        # obligatoria y DebtForm.save() (sobreescrito abajo) hace el guardado
        # real internamente.
        form.instance.sede_id = sede_id
        form.instance.datehour = now_local.strftime('%Y-%m-%d %I:%M %p')

        with transaction.atomic():
            form.save()
            debt = form.instance
            if not debt.pk:
                raise ActionError('No se pudo guardar la cuenta. Intente de nuevo.')
            DetDebt.objects.create(
                debt=debt, last_debt_date=debt.last_credit_date, datehour=debt.datehour,
                operation='+', quantity=debt.totalDebt, description=debt.description,
            )
        return {'id': debt.id}

    def _lock_debt(self, request, debt_id):
        try:
            return (Debt.objects.select_for_update()
                    .get(pk=debt_id, sede_id__in=allowed_sede_ids(request.user)))
        except Debt.DoesNotExist:
            raise ActionError(NOT_FOUND_MESSAGE)

    def _payment(self, request):
        p = request.POST
        debt_id = _to_int(p.get('idDebt'), 'Cuenta')
        amount = _to_decimal(p.get('totalPayment'), 'Abono', min_value=Decimal('0.01'))
        with transaction.atomic():
            debt = self._lock_debt(request, debt_id)
            if amount > debt.totalDebt:
                raise ActionError('El abono no puede ser mayor que la deuda.')
            now_local = timezone.localtime(timezone.now())
            debt.totalDebt = debt.totalDebt - amount
            debt.save(update_fields=['totalDebt'])
            DetDebt.objects.create(
                debt=debt, last_debt_date=date.today(), datehour=now_local.strftime('%Y-%m-%d %I:%M %p'),
                operation='-', quantity=amount, description=_clean(p.get('description')),
            )
        return {}

    def _increase(self, request):
        p = request.POST
        debt_id = _to_int(p.get('idIncreaseDebt'), 'Cuenta')
        amount = _to_decimal(p.get('totalPayment'), 'Monto', min_value=Decimal('0.01'))
        with transaction.atomic():
            debt = self._lock_debt(request, debt_id)
            now_local = timezone.localtime(timezone.now())
            debt.totalDebt = debt.totalDebt + amount
            debt.save(update_fields=['totalDebt'])
            DetDebt.objects.create(
                debt=debt, last_debt_date=date.today(), datehour=now_local.strftime('%Y-%m-%d %I:%M %p'),
                operation='+', quantity=amount, description=_clean(p.get('description')),
            )
        return {}

    def _delete(self, request):
        debt_id = _to_int(request.POST.get('id'), 'Cuenta')
        with transaction.atomic():
            debt = self._lock_debt(request, debt_id)
            debt.delete()
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Listado de cuentas por pagar'
        context['form'] = DebtForm()
        context['month'] = date.today().month
        context['monthName'] = getMonthName(int(date.today().month))
        context['year'] = date.today().year
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context


class DebtReportPdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    permission_required = 'view_debt'

    def link_callback(self, uri, rel):
        return safe_pdf_link_callback(uri)

    def _sede_scoped(self, request):
        queryset = Debt.objects.all()
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def getDebt(self, request, start, end):
        data = []
        try:
            queryset = self._sede_scoped(request).filter(last_credit_date__gte=start, last_credit_date__lte=end)
            for d in queryset:
                item = d.toJSON()
                item['dateformat'] = d.last_credit_date.strftime('%d/%m/%Y')
                data.append(item)
        except Exception:
            logger.exception('Error generando reporte de cuentas por pagar')
        return data

    def get(self, request, *args, **kwargs):
        try:
            template = get_template('debt/reportDebt.html')
            allDebts = self.getDebt(request, self.kwargs['start'], self.kwargs['end'])
            quantity = len(allDebts)
            total = sum(float(i['totalDebt']) for i in allDebts)

            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco; una URL absoluta con el Host de la petición no la
            # reconoce safe_pdf_link_callback (y con ALLOWED_HOSTS=['*'] sería SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))
            context = {
                'day': f"{self.kwargs['start']} - {self.kwargs['end']}",
                'allDebts': allDebts,
                'quantity': quantity,
                'total': total,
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
        except Exception:
            logger.exception('Error generando el PDF de cuentas por pagar')
        return HttpResponseRedirect(reverse_lazy('crud:debt_list'))
