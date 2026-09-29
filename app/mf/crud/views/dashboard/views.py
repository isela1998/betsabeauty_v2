from django.views.generic import TemplateView
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.db import transaction
from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth.mixins import LoginRequiredMixin
from mf.crud.mixins import ValidatePermissionMixin

from datetime import date, datetime

# CORREGIDO (multisede): Product -> ProductSede (price_bs/price_dl viven
# ahí ahora). Se quitó el import de Credit, que no se usaba en este archivo.
from mf.crud.models import Dolar, ProductSede, Sale, DetSale, DetCredit
from django.db.models.functions import Coalesce
from django.db.models import Sum

from mf.crud.functions import *
from mf.crud.sede_utils import resolve_write_sede_id


class DashboardView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    template_name = 'dashboard.html'
    permission_required = 'view_sale'

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        data = {}
        try:
            action = request.POST['action']
            if action == 'get_graph_sales':
                data = self.get_graph_sales()
            elif action == 'get_graph_products':
                data = {
                    'name': 'Ventas',
                    'text': 'Productos',
                    'colorByPoint': True,
                    'data': self.get_graph_products()
                }
            elif action == 'upDolar':
                # CORREGIDO: el chequeo anterior evaluaba el grupo antes que
                # is_superuser, así que un superusuario con un grupo sin el
                # permiso change_dolar quedaba bloqueado. _can_change_dolar()
                # revisa is_superuser primero.
                if not self._can_change_dolar():
                    data['error'] = 'Disculpe, usted no tiene permisos para ejecutar esta acción'
                    return JsonResponse(data, safe=False)

                if ',' in request.POST['dolar']:
                    data['error'] = 'Por favor, utiliza punto (.) en lugar de coma (,)'
                    return JsonResponse(data, safe=False)

                generalRate = float(request.POST['dolar'])
                with transaction.atomic():
                    if request.user.is_superuser:
                        # Superusuario: tasa GLOBAL (pk=1), afecta a TODAS las sedes.
                        dolar = Dolar.objects.get(pk=1)
                        dolar.dolar = generalRate
                        dolar.save()
                        self.update_prices(generalRate, sede_id=None)
                    else:
                        # Gestor: tasa PROPIA de su sede activa, no toca las demás.
                        sede_id = resolve_write_sede_id(request, request.POST.get('sede'))
                        Dolar.objects.update_or_create(sede_id=sede_id, defaults={'dolar': generalRate})
                        self.update_prices(generalRate, sede_id=sede_id)
            else:
                data['error'] = 'Ha ocurrido un error'
        except Exception as e:
            data['error'] = str(e)
        return JsonResponse(data, safe=False)

    def _can_change_dolar(self):
        """
        Igual chequeo que usa la acción upDolar (permiso 'change_dolar'),
        para decidir si se muestra el enlace/modal de "Actualizar tasa".
        Antes el template lo ocultaba a cualquiera que no fuera superusuario,
        lo que impedía a un Gestor autorizado usarlo.
        """
        if self.request.user.is_superuser:
            return True
        group = self.request.user.groups.first()
        return bool(group) and ValidatePermissions(['change_dolar'], group)

    def _sede_activa_id(self):
        """
        NUEVO (multisede): sede con la que trabaja el usuario en esta
        sesión (la fija el login, y el selector del header la puede
        cambiar). None significa "todas las sedes" — en la práctica solo
        aplica a un superusuario, que es el único que puede quedarse sin
        sede seleccionada.
        """
        return self.request.session.get('sede_id')

    def update_prices(self, dl, sede_id=None):
        """Recalcula price_bs/price. Con sede_id=None (tasa global, solo
        superusuario) recalcula TODAS las sedes; con una sede puntual (tasa
        propia de un Gestor) recalcula SOLO esa sede."""
        rate, cent, iva = Decimal(str(dl)), Decimal('0.01'), Decimal('1.16')
        queryset = ProductSede.objects.all()
        if sede_id is not None:
            queryset = queryset.filter(sede_id=sede_id)
        with transaction.atomic():
            for ps in queryset:
                ps.price_bs = (ps.price_dl * rate).quantize(cent, ROUND_HALF_UP)
                ps.price = (ps.price_bs / iva).quantize(cent, ROUND_HALF_UP)
                ps.save(update_fields=['price_bs', 'price'])

    def get_graph_sales(self):
        data_contado = []
        data_credito = []
        data_abonos = []
        sede_id = self._sede_activa_id()

        try:
            year = datetime.now().year
            for m in range(1, 13):
                ventas_mes = Sale.objects.filter(datejoined__year=year, datejoined__month=m)
                credit_mes = DetCredit.objects.filter(last_credit_date__year=year, last_credit_date__month=m)

                if sede_id:
                    ventas_mes = ventas_mes.filter(sede_id=sede_id)
                    credit_mes = credit_mes.filter(credit__sede_id=sede_id)

                # Ventas al contado (status=0)
                total_contado = ventas_mes.filter(status=0).aggregate(
                    r=Coalesce(Sum('total'), 0.0)).get('r')
                data_contado.append(float(total_contado))

                # Ventas a crédito (status=1)
                total_credito = ventas_mes.filter(status=1).aggregate(
                    r=Coalesce(Sum('total'), 0.0)).get('r')
                data_credito.append(float(total_credito))

                # Créditos cobrados
                total_abonos = credit_mes.filter(
                    status=1, operation='-'
                ).exclude(status=0).exclude(status=2).aggregate(
                    r=Coalesce(Sum('quantity'), 0.0)).get('r')
                data_abonos.append(float(total_abonos))

        except Exception as e:
            print(f"Error en la gráfica: {e}")

        return [
            {'name': 'Ventas al Contado', 'data': data_contado, 'color': '#2ecc71'},
            {'name': 'Ventas a Crédito', 'data': data_credito, 'color': '#f6c23e'},
            {'name': 'Abonos de Créditos', 'data': data_abonos, 'color': '#40e0d0'},
        ]

    def get_graph_products(self):
        data = []
        year = datetime.now().year
        month = datetime.now().month
        sede_id = self._sede_activa_id()
        try:
            qs = DetSale.objects.filter(
                sale__datejoined__year=year,
                sale__datejoined__month=month,
                prod__status=1
            )
            # NUEVO (multisede)
            if sede_id:
                qs = qs.filter(sale__sede_id=sede_id)

            sales_data = qs.values('prod__brand', 'prod__product').annotate(
                total_qty=Sum('quantity')
            ).order_by('-total_qty')[:15]

            for item in sales_data:
                data.append({
                    'name': f"{item['prod__brand']} {item['prod__product']}",
                    'y': float(item['total_qty'])
                })
        except Exception as e:
            print(f"Error en productos: {e}")

        return data

    def get_name_month(self):
        meses = {
            1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril', 5: 'Mayo', 6: 'Junio',
            7: 'Julio', 8: 'Agosto', 9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre',
        }
        return meses.get(datetime.now().month, '')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['panel'] = 'PRINCIPAL'
        context['today'] = date.today()
        context['dl'] = get_dollar(self._sede_activa_id())
        context['can_change_dolar'] = self._can_change_dolar()
        context['month'] = self.get_name_month()
        context['year'] = datetime.now().year
        context['title_pag'] = 'Panel principal'
        context['title'] = 'INICIO'
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        context['data'] = getCompanyData()
        return context
