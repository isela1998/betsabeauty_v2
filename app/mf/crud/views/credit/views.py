## Créditos ("fiado"): multisede. Cada Credit ya está anclado a UNA sede
## (unique_together con el cliente, ver models.py); aquí solo falta que las
## lecturas/escrituras respeten esa sede. Ver mf/crud/sede_utils.py.
import logging
import os
from datetime import date, datetime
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

from mf.crud.functions import getCompanyData, get_events_today, get_q_events_today, getMonthName, getStaticUrl
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import Credit, DetCredit, Method_pay
from mf.crud.sede_utils import allowed_sede_ids, get_active_sede_id
from mf.crud.view_utils import (
    ActionError, RequirePermissionsMixin, safe_pdf_link_callback,
    clean as _clean, to_int as _to_int, to_decimal as _to_decimal, get_rate as _get_rate,
)

logger = logging.getLogger(__name__)

NOT_FOUND_MESSAGE = 'El crédito no existe o usted no tiene acceso a su sede.'


class CreditListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'credit/list.html'
    permission_required = 'view_credit'

    ACTIONS = {
        'searchdata': ('_search_data', None),
        'searchdata2': ('_search_detail', None),
        'payment': ('_payment', ['change_credit']),
        'delete': ('_delete', ['delete_credit']),
        'deleteItem': ('_delete_item', ['change_credit']),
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
            logger.warning('IntegrityError en CreditListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en CreditListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    def _sede_scoped(self, request):
        queryset = Credit.objects.select_related('client', 'sede')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        p = request.POST
        show_all_dates = _to_int(p.get('all', '0'), 'Filtro') == 1
        include_paid = _to_int(p.get('include', '0'), 'Filtro') == 1
        rate = _get_rate()

        queryset = self._sede_scoped(request)
        if not show_all_dates:
            start = p.get('start')
            end = p.get('end')
            if start:
                queryset = queryset.filter(last_credit_date__gte=start)
            if end:
                queryset = queryset.filter(last_credit_date__lte=end)
        if not include_paid:
            queryset = queryset.exclude(totalDebt__lte=0)

        data = []
        for credit in queryset:
            item = credit.toJSON()
            item['dl'] = float(rate)
            item['totalDebtBs'] = float((credit.totalDebt * rate).quantize(Decimal('0.01')))
            data.append(item)
        return data

    def _search_detail(self, request):
        credit_id = _to_int(request.POST.get('id'), 'Crédito')
        if not self._sede_scoped(request).filter(pk=credit_id).exists():
            raise ActionError(NOT_FOUND_MESSAGE)
        queryset = (DetCredit.objects
                    .filter(credit_id=credit_id).exclude(status=0)
                    .select_related('method_pay', 'sale').order_by('id'))
        return [det.toJSON() for det in queryset]

    def _lock_credit(self, request, credit_id):
        try:
            return (Credit.objects.select_for_update()
                    .get(pk=credit_id, sede_id__in=allowed_sede_ids(request.user)))
        except Credit.DoesNotExist:
            raise ActionError(NOT_FOUND_MESSAGE)

    def _payment(self, request):
        p = request.POST
        credit_id = _to_int(p.get('idCredit'), 'Crédito')
        total_payment = _to_decimal(p.get('totalPayment'), 'Monto a abonar', min_value=Decimal('0.01'))
        try:
            method = Method_pay.objects.get(pk=_to_int(p.get('method_pay'), 'Método de pago'))
        except Method_pay.DoesNotExist:
            raise ActionError('Método de pago inválido.')

        rate = _get_rate()
        if rate <= 0:
            raise ActionError('La tasa del dólar configurada no es válida.')

        date_joined_str = _clean(p.get('datejoined'))
        if date_joined_str:
            try:
                date_obj = datetime.strptime(date_joined_str, '%Y-%m-%d').date()
            except ValueError:
                raise ActionError('Fecha inválida.')
            date_hour = datetime.combine(date_obj, timezone.localtime(timezone.now()).time())
        else:
            date_obj = date.today()
            date_hour = timezone.localtime(timezone.now())

        with transaction.atomic():
            credit = self._lock_credit(request, credit_id)

            # El monto se convierte SIEMPRE a $ antes de compararlo con la
            # deuda (que está en $): compararlos sin convertir, como hacía el
            # código anterior, mezclaba unidades cuando se pagaba en Bs.
            if method.type_symbol == 'Bs':
                amount_bs = total_payment
                amount = (total_payment / rate).quantize(Decimal('0.01'))
            else:
                amount = total_payment
                amount_bs = (total_payment * rate).quantize(Decimal('0.01'))

            if amount > credit.totalDebt:
                raise ActionError('El abono no puede ser mayor que la deuda.')

            credit.totalDebt = credit.totalDebt - amount
            credit.save(update_fields=['totalDebt'])

            DetCredit.objects.create(
                credit=credit, last_credit_date=date_obj, method_pay=method,
                datehour=date_hour.strftime('%Y-%m-%d %I:%M %p'), operation='-',
                quantity=amount, quantitybs=amount_bs,
                description=f'Método: {method.name}. {_clean(p.get("description"))}',
            )

            if _clean(p.get('checkPayAll')) == '1' and credit.totalDebt > 0:
                residuo = credit.totalDebt
                DetCredit.objects.create(
                    credit=credit, last_credit_date=date_obj, method_pay_id=1,
                    datehour=date_hour.strftime('%Y-%m-%d %I:%M %p'), operation='-',
                    quantity=residuo, quantitybs=(residuo * rate).quantize(Decimal('0.01')),
                    description='Marcado manualmente como pagado', status=2,
                )
                credit.totalDebt = Decimal('0')
                credit.save(update_fields=['totalDebt'])
        return {}

    def _delete(self, request):
        credit_id = _to_int(request.POST.get('id'), 'Crédito')
        with transaction.atomic():
            credit = self._lock_credit(request, credit_id)
            credit.delete()
        return {}

    def _delete_item(self, request):
        det_id = _to_int(request.POST.get('id'), 'Abono')
        with transaction.atomic():
            try:
                det = (DetCredit.objects.select_related('credit')
                       .get(pk=det_id, credit__sede_id__in=allowed_sede_ids(request.user)))
            except DetCredit.DoesNotExist:
                raise ActionError('El abono no existe o usted no tiene acceso a su sede.')
            credit = Credit.objects.select_for_update().get(pk=det.credit_id)
            credit.totalDebt = credit.totalDebt + det.quantity
            credit.save(update_fields=['totalDebt'])
            det.status = 0
            det.save(update_fields=['status'])
        return {}

    # ------------------------------------------------------------------
    def get_methods_pay(self):
        return [m.toJSON() for m in Method_pay.objects.exclude(pk=1)]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Listado de Creditos'
        context['month'] = date.today().month
        context['monthName'] = getMonthName(int(date.today().month))
        context['year'] = date.today().year
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        context['methods'] = self.get_methods_pay()
        return context


class CreditReportPdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    permission_required = 'view_credit'

    def link_callback(self, uri, rel):
        return safe_pdf_link_callback(uri)

    def _sede_scoped(self, request):
        queryset = Credit.objects.all()
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def getCredit(self, request, start, end):
        data = []
        try:
            queryset = self._sede_scoped(request).filter(last_credit_date__gte=start, last_credit_date__lte=end)
            for c in queryset:
                item = c.toJSON()
                item['dateformat'] = c.last_credit_date.strftime('%d/%m/%Y')
                data.append(item)
        except Exception:
            logger.exception('Error generando reporte de créditos')
        return data

    def get(self, request, *args, **kwargs):
        try:
            template = get_template('credit/reportCredit.html')
            allCredits = self.getCredit(request, self.kwargs['start'], self.kwargs['end'])
            quantity = len(allCredits)
            total = sum(float(i['totalDebt']) for i in allCredits)

            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco; una URL absoluta con el Host de la petición no la
            # reconoce safe_pdf_link_callback (y con ALLOWED_HOSTS=['*'] sería SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))
            context = {
                'day': f"{self.kwargs['start']} - {self.kwargs['end']}",
                'allCredits': allCredits,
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
            logger.exception('Error generando el PDF de créditos')
        return HttpResponseRedirect(reverse_lazy('crud:credit_list'))
