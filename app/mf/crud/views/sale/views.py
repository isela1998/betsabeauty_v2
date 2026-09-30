## Ventas: multisede. Precio/costo/stock se leen y ajustan en ProductSede
## (nunca en Product), y cada venta/crédito/presupuesto/movimiento de caja
## queda anclado a UNA sede (la activa de la sesión, o la elegida
## explícitamente por un superusuario). Ver mf/crud/sede_utils.py.
import json
import logging
import os
from datetime import date

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.loader import get_template
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import CreateView, TemplateView
from xhtml2pdf import pisa

from mf.crud.forms import CashMovementForm, ClientForm, MethodPayForm, ProductForm, ProductSedeForm, SaleForm
from mf.crud.functions import (
    getCompanyData, get_dollar, get_events_today, get_q_events_today, getMonthName, getStaticUrl,
)
from mf.crud.mixins import ValidatePermissionMixin
from mf.crud.models import (
    Budget, CashMovement, Client, Credit, CuentaPorCobrarCashea, DetBudget, DetCredit, DetSale,
    Method_pay, ProductSede, Sale,
)
from mf.crud.sede_utils import (
    allowed_sede_ids, get_active_sede_id, next_budget_number, next_invoice_number, resolve_write_sede_id,
)
from mf.crud.view_utils import (
    ActionError, ConcurrencyConflict, RequirePermissionsMixin, safe_pdf_link_callback,
    clean as _clean, to_int as _to_int, to_decimal as _to_decimal,
    form_errors as _form_errors, get_rate as _get_rate, has_permissions,
)
from decimal import Decimal

logger = logging.getLogger(__name__)

NOT_FOUND_MESSAGE = 'El producto ya no existe en esta sede o usted no tiene acceso a él. Actualice la lista e intente de nuevo.'


def _number(value):
    return float(value)


def _quantity(value):
    return int(value) if value == value.to_integral_value() else float(value)


class SaleListView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, TemplateView):
    template_name = 'sale/list.html'
    permission_required = 'view_sale'

    # acción -> (método, permisos requeridos). 'view_sale' ya lo exige el
    # acceso a la vista; 'return' anula una factura, así que pide un
    # permiso de escritura aparte (antes cualquiera que pudiera VER el
    # listado también podía anular facturas).
    ACTIONS = {
        'searchdata': ('_search_data', None),
        'return': ('_return_sale', ['change_sale']),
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
        except ConcurrencyConflict as e:
            data = {'error': str(e), 'conflict': True}
        except ActionError as e:
            data = {'error': str(e)}
        except PermissionDenied as e:
            data = {'error': str(e) or 'Disculpe, usted no tiene permisos para ejecutar esta acción.'}
        except IntegrityError:
            logger.warning('IntegrityError en SaleListView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la lista e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en SaleListView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    # Acciones
    # ------------------------------------------------------------------
    def _sede_scoped_sales(self, request):
        queryset = Sale.objects.select_related('client', 'method_pay', 'method_pay1', 'method_pay2', 'sede')
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return queryset.filter(sede_id=sede_id)
        return queryset.filter(sede_id__in=allowed_sede_ids(request.user))

    def _search_data(self, request):
        start = request.POST.get('start')
        end = request.POST.get('end')
        queryset = self._sede_scoped_sales(request)
        if start:
            queryset = queryset.filter(datejoined__gte=start)
        if end:
            queryset = queryset.filter(datejoined__lte=end)

        status_labels = {
            0: ('badge badge-success text-dark pointer-1', 'Pagada'),
            1: ('badge badge-warning text-dark pointer-1', 'Crédito'),
            2: ('badge badge-danger text-dark pointer-1', 'Anulada'),
        }
        data = []
        for sale in queryset:
            item = sale.toJSON()
            css, status_name = status_labels.get(sale.status, ('badge badge-secondary text-white', 'Desconocido'))
            item['statusName'] = status_name
            item['css'] = css
            data.append(item)
        return data

    def _return_sale(self, request):
        """
        Anula una factura: repone el stock (en ProductSede, con bloqueo de
        fila y versión) y, si era a crédito, revierte la deuda y borra sus
        abonos asociados. Todo dentro de UNA transacción: si algo falla a
        mitad de camino, no queda stock repuesto sin la venta anulada (o
        viceversa).

        Orden de bloqueo: Sale -> Credit -> ProductSede (por prod_id). Es el
        MISMO orden que usa _add_sale (Sede/Credit antes que ProductSede),
        para que una venta y una anulación concurrentes sobre el mismo
        crédito y los mismos productos nunca se esperen en direcciones
        opuestas (interbloqueo).
        """
        sale_id = _to_int(request.POST.get('id'), 'Venta')
        allowed = allowed_sede_ids(request.user)
        with transaction.atomic():
            try:
                sale = Sale.objects.select_for_update().get(pk=sale_id, sede_id__in=allowed)
            except Sale.DoesNotExist:
                raise ActionError('La venta no existe o usted no tiene acceso a su sede.')
            if sale.status == 2:
                raise ActionError('Ya esta venta fue anulada anteriormente.')
            if CuentaPorCobrarCashea.objects.filter(venta=sale).exists():
                raise ActionError(
                    'Esta venta tiene un pago Cashea asociado y no se puede anular directamente. '
                    'Contacte a un administrador si de verdad necesita revertirla.'
                )

            if sale.type_sale == 'Crédito':
                det_credits = DetCredit.objects.filter(sale=sale).order_by('credit_id')
                for dc in det_credits:
                    credit = Credit.objects.select_for_update().get(pk=dc.credit_id)
                    credit.totalDebt = credit.totalDebt - dc.quantity
                    credit.save(update_fields=['totalDebt'])
                    dc.delete()

            # Orden fijo (por prod_id) para no chocar en dirección opuesta con
            # una venta o anulación concurrente que toque los mismos productos.
            det = DetSale.objects.filter(sale=sale).order_by('prod_id')
            for i in det:
                try:
                    ps = (ProductSede.objects
                          .select_for_update(of=('self',))
                          .get(product_id=i.prod_id, sede_id=sale.sede_id))
                except ProductSede.DoesNotExist:
                    raise ActionError(NOT_FOUND_MESSAGE)
                ps.quantity = ps.quantity + i.quantity
                ps.version += 1
                ps.save(update_fields=['quantity', 'version'])

            sale.status = 2
            sale.save(update_fields=['status'])
        return {}

    # ------------------------------------------------------------------
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Listado de Ventas'
        context['create_url'] = reverse_lazy('crud:sale_create')
        # Ventas necesita 'view_sale' para facturar pero no debe ver el botón
        # de reportes (gateado además en el servidor por SalesPdfView).
        context['puede_ver_reportes'] = has_permissions(self.request.user, ['view_sale_reports'])
        context['dl'] = get_dollar()
        context['list_url'] = reverse_lazy('crud:sale_list')
        context['month'] = date.today().month
        context['monthName'] = getMonthName(int(date.today().month))
        context['year'] = date.today().year
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context


class SaleCreateView(LoginRequiredMixin, ValidatePermissionMixin, RequirePermissionsMixin, CreateView):
    model = Sale
    form_class = SaleForm
    template_name = 'sale/create.html'
    permission_required = 'add_sale'

    # 'addProduct' toca el catálogo/inventario compartido: requiere el
    # permiso de Productos aparte del de Ventas.
    ACTIONS = {
        'search_products': ('_search_products', None),
        'search_client': ('_search_client', None),
        'add': ('_add_sale', None),
        'cashMovement': ('_cash_movement', None),
        'addBudget': ('_add_budget', None),
        'addClient': ('_add_client', None),
        'addProduct': ('_add_product', ['add_product']),
    }

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        try:
            action = request.POST.get('action', '')
            if action not in self.ACTIONS:
                raise ActionError('No ha ingresado a ninguna opción.')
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
            logger.warning('IntegrityError en SaleCreateView', exc_info=True)
            data = {'error': 'No se pudo guardar porque otro usuario registró o modificó el mismo dato '
                             'al mismo tiempo. Actualice la página e intente de nuevo.'}
        except Exception:
            logger.exception('Error inesperado en SaleCreateView')
            data = {'error': 'Ha ocurrido un error inesperado. Intente de nuevo.'}
        return JsonResponse(data, safe=False)

    # ------------------------------------------------------------------
    # Búsquedas (de solo lectura, escritorio de la venta)
    # ------------------------------------------------------------------
    def _search_products(self, request):
        term = _clean(request.POST.get('term'))
        if not term:
            return []
        sede_id = get_active_sede_id(request)
        if sede_id is None:
            raise ActionError('Seleccione una sede activa para vender.')

        q = Q(product__code__icontains=term) | Q(product__product__icontains=term) | Q(product__brand__icontains=term)
        queryset = (ProductSede.objects
                    .filter(q, status=1, product__status=1, sede_id=sede_id, quantity__gt=0)
                    .select_related('product__category', 'product__type_product')
                    .order_by('id')[:15])
        data = []
        for ps in queryset:
            p = ps.product
            item = p.toJSON()
            item['price_dl'] = _number(ps.price_dl)
            item['price_bs'] = _number(ps.price_bs)
            item['initial'] = _quantity(ps.quantity)
            item['text'] = (f'||{p.code}|| - {p.brand} {p.product} ({p.type_product.name}) - '
                             f'$: {ps.price_dl:.2f} / Bs: {ps.price_bs:.2f}')
            data.append(item)
        return data

    def _search_client(self, request):
        term = _clean(request.POST.get('term'))
        if not term:
            return []
        q = Q(names__icontains=term) | Q(ci__icontains=term)
        data = []
        for c in Client.objects.filter(q)[:10]:
            item = c.toJSON()
            item['text'] = f'{c.names} {c.identity}-{c.ci}'
            data.append(item)
        return data

    # ------------------------------------------------------------------
    # Escritura
    # ------------------------------------------------------------------
    def _add_client(self, request):
        form = ClientForm(request.POST)
        if not form.is_valid():
            raise ActionError(_form_errors(form))
        # ClientForm.save() está sobreescrito en forms.py y devuelve un dict
        # de control (no la instancia guardada); el guardado real ocurre
        # igual, así que se usa form.instance para obtener el cliente creado.
        # Ese mismo override atrapa cualquier excepción del guardado real
        # (p. ej. una colisión de CI/RIF por una carrera con otra petición)
        # y la convierte en un dict silencioso: si eso pasa, cli.pk queda en
        # None y hay que avisarlo en vez de responder como si hubiera éxito.
        form.save()
        cli = form.instance
        if not cli.pk:
            raise ActionError('No se pudo guardar el cliente. Verifique el CI/RIF e intente de nuevo.')
        return {'id': cli.pk, 'names': cli.names, 'ci': f'{cli.identity}-{cli.ci}'}

    def _add_product(self, request):
        # Delega en la MISMA lógica de alta de Productos (catálogo + su
        # ProductSede en la sede activa): así una corrección de seguridad ahí
        # también cubre este atajo dentro de la pantalla de Ventas.
        from mf.crud.views.product.views import ProductListView
        return ProductListView()._add(request)

    def _cash_movement(self, request):
        p = request.POST
        sede_id = resolve_write_sede_id(request, p.get('sede'))
        tipo = _clean(p.get('tipo'))
        if tipo not in ('INGRESO', 'EGRESO'):
            raise ActionError('Tipo de movimiento inválido.')
        try:
            method = Method_pay.objects.get(pk=_to_int(p.get('method_pay'), 'Método de pago'))
        except Method_pay.DoesNotExist:
            raise ActionError('Método de pago inválido.')

        amount = _to_decimal(p.get('amount_bs'), 'Monto', min_value=Decimal('0.01'))
        rate = _get_rate()
        if rate <= 0:
            raise ActionError('La tasa del dólar configurada no es válida.')

        movement = CashMovement(
            sede_id=sede_id, user_id=request.user.id, tipo=tipo, method_pay=method,
            description=_clean(p.get('description')),
        )
        if method.type_symbol == 'Bs':
            movement.amount_bs = amount
            movement.amount_dl = (amount / rate).quantize(Decimal('0.01'))
        else:
            movement.amount_dl = amount
            movement.amount_bs = (amount * rate).quantize(Decimal('0.01'))
        movement.save()
        return {}

    def _add_budget(self, request):
        p = request.POST
        sede_id = resolve_write_sede_id(request, p.get('sede'))
        client_id = _to_int(p.get('searchClient'), 'Cliente')
        if not Client.objects.filter(pk=client_id).exists():
            raise ActionError('Cliente inválido.')
        try:
            sales_payload = json.loads(p.get('sales', '{}'))
        except (TypeError, ValueError):
            raise ActionError('Datos del presupuesto inválidos.')
        items = sales_payload.get('products') or []
        if not items:
            raise ActionError('Debe agregar al menos un producto.')

        total = _to_decimal(p.get('quantity_dolars'), 'Total')
        discount = _to_decimal(sales_payload.get('discount', '0'), 'Descuento')
        rate = _get_rate()

        with transaction.atomic():
            budget = Budget.objects.create(
                user=request.user.username,
                sede_id=sede_id,
                budget_number=next_budget_number(sede_id),
                client_id=client_id,
                datejoined=date.today(),
                subtotal=total + discount,
                discount=discount,
                total=total,
                type_sale='Presupuesto',
                description=_clean(p.get('description')),
                rate=rate,
            )
            for item in items:
                prod_id = _to_int(item.get('id'), 'Producto')
                qty = _to_decimal(item.get('quantity'), 'Cantidad', min_value=Decimal('0.001'), places=3)
                try:
                    ps = ProductSede.objects.get(product_id=prod_id, sede_id=sede_id, status=1, product__status=1)
                except ProductSede.DoesNotExist:
                    raise ActionError(NOT_FOUND_MESSAGE)
                DetBudget.objects.create(
                    budget=budget, prod_id=prod_id, price=ps.price_dl,
                    quantity=qty, total=ps.price_dl * qty, rate=rate,
                )
        return {'id': budget.id}

    def _cashea_payment(self, p, methods, receiveds, rate):
        """
        Detecta si alguno de los 3 pagos de la venta es Cashea (compra ahora,
        paga después): si es así, exige y valida el ID de transacción y
        devuelve (id_transaccion, monto_financiado_usd). Si ninguno lo es,
        devuelve (None, None) — no se crea ninguna cuenta por cobrar.

        monto_financiado siempre queda en $ (si el método usado cobra en Bs,
        se convierte con la tasa de la venta) para que sume directo contra
        'Ventas a crédito' en el reporte, sin lógica de moneda aparte.
        """
        cashea_method = Method_pay.objects.filter(es_cashea=True).first()
        if cashea_method is None:
            return None, None

        cashea_slots = [
            (method_id, amount) for method_id, amount in zip(methods, receiveds)
            if method_id == cashea_method.id
        ]
        if not cashea_slots:
            return None, None
        if len(cashea_slots) > 1:
            raise ActionError('Solo puede haber un pago con Cashea por venta.')

        _, amount = cashea_slots[0]
        if amount <= 0:
            raise ActionError('El monto financiado por Cashea debe ser mayor que 0.')

        transaction_id = _clean(p.get('cashea_transaction_id'))
        if not transaction_id:
            raise ActionError('Debe ingresar el ID de transacción de Cashea.')
        if CuentaPorCobrarCashea.objects.filter(id_transaccion_cashea=transaction_id).exists():
            raise ActionError('Ese ID de transacción de Cashea ya fue registrado en otra venta.')

        monto_financiado = amount if cashea_method.type_symbol == '$' else (amount / rate).quantize(Decimal('0.01'))
        return transaction_id, monto_financiado

    def _add_sale(self, request):
        p = request.POST
        sede_id = resolve_write_sede_id(request, p.get('sede'))
        client_id = _to_int(p.get('searchClient'), 'Cliente')
        if not Client.objects.filter(pk=client_id).exists():
            raise ActionError('Cliente inválido.')
        try:
            sales_payload = json.loads(p.get('sales', '{}'))
        except (TypeError, ValueError):
            raise ActionError('Datos de la venta inválidos.')
        items = sales_payload.get('products') or []
        if not items:
            raise ActionError('Debe agregar al menos un producto.')
        # Orden fijo (por product_id) para que dos ventas con productos en
        # común nunca se bloqueen en direcciones opuestas (deadlock).
        items = sorted(items, key=lambda i: _to_int(i.get('id'), 'Producto'))

        type_sale_raw = p.get('inlineRadioOptions')
        if type_sale_raw not in ('option1', 'option2'):
            raise ActionError('Seleccione el tipo de venta.')
        is_credit = (type_sale_raw == 'option2')

        total = _to_decimal(sales_payload.get('total'), 'Total')
        discount = _to_decimal(sales_payload.get('discount', '0'), 'Descuento')
        rate = _get_rate()

        with transaction.atomic():
            now_local = timezone.localtime(timezone.now())
            sale = Sale(
                user=request.user.username,
                sede_id=sede_id,
                client_id=client_id,
                datejoined=date.today(),
                datehour=now_local.strftime('%Y-%m-%d %I:%M %p'),
                invoice_number=next_invoice_number(sede_id),
                subtotal=total + discount,
                discount=discount,
                total=total,
                totalBs=total * rate,
                rate=rate,
                description=_clean(p.get('description')),
            )

            if is_credit:
                sale.type_sale = 'Crédito'
                sale.method_pay_id = 1
                sale.method_pay1_id = 1
                sale.method_pay2_id = 1
                sale.status = 1
            else:
                sale.type_sale = 'Al Contado'
                sale.method_pay_id = _to_int(p.get('method_pay'), 'Método de pago')
                sale.received = _to_decimal(p.get('received', '0'), 'Recibido')
                sale.method_pay1_id = _to_int(p.get('method_pay1'), 'Método de pago')
                sale.received1 = _to_decimal(p.get('received1', '0'), 'Recibido')
                sale.method_pay2_id = _to_int(p.get('method_pay2'), 'Método de pago')
                sale.received2 = _to_decimal(p.get('received2', '0'), 'Recibido')

            cashea_transaction_id, cashea_monto = (None, None)
            if not is_credit:
                cashea_transaction_id, cashea_monto = self._cashea_payment(
                    p,
                    (sale.method_pay_id, sale.method_pay1_id, sale.method_pay2_id),
                    (sale.received, sale.received1, sale.received2),
                    rate,
                )

            sale.save()

            if cashea_transaction_id is not None:
                CuentaPorCobrarCashea.objects.create(
                    venta=sale, id_transaccion_cashea=cashea_transaction_id,
                    monto_financiado=cashea_monto, fecha_venta=sale.datejoined,
                )

            if is_credit:
                today = date.today()
                # El crédito ("fiado") es independiente por sede: se busca/crea
                # por (cliente, sede), nunca solo por cliente.
                try:
                    credit = Credit.objects.select_for_update().get(client_id=client_id, sede_id=sede_id)
                    credit.last_credit_date = today
                    credit.datehour = sale.datehour
                    credit.totalDebt = credit.totalDebt + total
                    credit.save(update_fields=['last_credit_date', 'datehour', 'totalDebt'])
                except Credit.DoesNotExist:
                    credit = Credit.objects.create(
                        client_id=client_id, sede_id=sede_id,
                        last_credit_date=today, datehour=sale.datehour, totalDebt=total,
                    )
                DetCredit.objects.create(
                    credit=credit, sale=sale, last_credit_date=today, datehour=sale.datehour,
                    method_pay_id=1, operation='+', quantity=total, quantitybs=total * rate,
                    description=f'Factura # {sale.invoice_number}',
                )

            for item in items:
                prod_id = _to_int(item.get('id'), 'Producto')
                qty = _to_decimal(item.get('quantity'), 'Cantidad', min_value=Decimal('0.001'), places=3)
                try:
                    ps = (ProductSede.objects
                          .select_for_update(of=('self',))
                          .select_related('product__category', 'product__type_product')
                          .get(product_id=prod_id, sede_id=sede_id, status=1, product__status=1))
                except ProductSede.DoesNotExist:
                    raise ActionError(NOT_FOUND_MESSAGE)

                if ps.quantity < qty:
                    raise ActionError(
                        f"Stock insuficiente para '{ps.product.category.name} - {ps.product.product} "
                        f"({ps.product.type_product.name})'. Disponible: {_quantity(ps.quantity)}, "
                        f"Solicitado: {_quantity(qty)}."
                    )
                ps.quantity = ps.quantity - qty
                ps.version += 1
                ps.save(update_fields=['quantity', 'version'])

                DetSale.objects.create(
                    sale=sale, prod_id=prod_id, quantity=qty,
                    price=ps.price_dl, total=ps.price_dl * qty, rate=rate,
                )

        return {'id': sale.id}

    # ------------------------------------------------------------------
    def get_methods_pay(self):
        return [m.toJSON() for m in Method_pay.objects.all()]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'MÓDULO DE FACTURACIÓN - NUEVA VENTA'
        context['formClient'] = ClientForm()
        context['formMethod'] = MethodPayForm()
        context['formProduct'] = ProductForm()
        context['formProductSede'] = ProductSedeForm()
        context['formCashMovement'] = CashMovementForm()
        context['methods'] = self.get_methods_pay()
        cashea_method = Method_pay.objects.filter(es_cashea=True).first()
        context['cashea_method_id'] = cashea_method.id if cashea_method else None
        context['action'] = 'add'
        context['dl1'] = get_dollar()
        context['det'] = []
        context['cli'] = []
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        return context


class SaleInvoicePdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    permission_required = 'view_sale'

    def link_callback(self, uri, rel):
        return safe_pdf_link_callback(uri)

    def get(self, request, *args, **kwargs):
        try:
            sale = Sale.objects.select_related('client', 'sede').get(
                pk=self.kwargs['s'], sede_id__in=allowed_sede_ids(request.user),
            )
            template = get_template('sale/invoice.html')
            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco; una URL absoluta con el Host de la petición no la
            # reconoce safe_pdf_link_callback (y con ALLOWED_HOSTS=['*'] sería SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))
            context = {
                'sale': sale,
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
        except Sale.DoesNotExist:
            logger.warning('Intento de imprimir una venta inexistente o de otra sede (id=%s)', self.kwargs.get('s'))
        except Exception:
            logger.exception('Error generando el PDF de factura')
        return HttpResponseRedirect(reverse_lazy('crud:sale_list'))


class SalesPdfView(LoginRequiredMixin, ValidatePermissionMixin, TemplateView):
    # Permiso aparte de 'view_sale': Ventas necesita ver/crear facturas pero
    # no debe poder generar reportes/estadísticas de ventas.
    permission_required = 'view_sale_reports'

    def link_callback(self, uri, rel):
        return safe_pdf_link_callback(uri)

    def _scope(self, request):
        """(filtro para Sale/CashMovement, filtro para DetCredit, filtro para DetSale, filtro para CuentaPorCobrarCashea).

        Cashea es UNA sola cuenta compartida por todas las sedes: un mismo
        lote conciliado puede incluir montos de varias sedes a la vez. Por
        eso la atribución NO es por lote (ConciliacionCashea no tiene sede):
        es por CUENTA individual (CuentaPorCobrarCashea.venta.sede, que sí es
        exacta), así el reporte de una sede solo ve lo que realmente es suyo,
        no el lote completo.
        """
        sede_id = get_active_sede_id(request)
        if sede_id is not None:
            return (Q(sede_id=sede_id), Q(credit__sede_id=sede_id), Q(sale__sede_id=sede_id),
                    Q(venta__sede_id=sede_id))
        allowed = allowed_sede_ids(request.user)
        return (Q(sede_id__in=allowed), Q(credit__sede_id__in=allowed), Q(sale__sede_id__in=allowed),
                Q(venta__sede_id__in=allowed))

    def getByPayMethod(self, start, end, sale_scope, credit_scope):
        """
        Para el total en $ de cada método y el gran total general, NUNCA se
        suman montos en Bs de varios días y se convierten con la tasa de
        HOY: eso da un número incorrecto en cuanto la tasa cambia de un día
        a otro dentro del rango. En vez de eso, cada monto en Bs se convierte
        con la tasa que ya quedó congelada en ESA venta (Sale.rate) o, para
        movimientos de caja y abonos de crédito, se usa el equivalente en $
        que ya se guardó al registrarlos (amount_dl / quantity).
        """
        data = []
        grand_total_usd = 0.0

        try:
            sales = Sale.objects.filter(sale_scope, datejoined__gte=start, datejoined__lte=end).exclude(status=2)
            credits = (DetCredit.objects
                       .filter(credit_scope, last_credit_date__gte=start, last_credit_date__lte=end)
                       .exclude(operation='+').exclude(status=0).exclude(status=2))

            for m in Method_pay.objects.all().exclude(pk=1):
                idMethodPay = m.id
                name = m.name
                type_total = m.type_symbol

                sales_amount = 0.0
                sales_amount_usd = 0.0
                payments_amount = 0.0
                cash_in = 0.0
                cash_out = 0.0
                quantity = 0

                for s in sales:
                    sale_rate = float(s.rate) if s.rate else 0.0
                    for received, method_id in (
                        (s.received, s.method_pay_id),
                        (s.received1, s.method_pay1_id),
                        (s.received2, s.method_pay2_id),
                    ):
                        if method_id != idMethodPay or float(received) <= 0:
                            continue
                        amount = float(received)
                        sales_amount += amount
                        sales_amount_usd += amount if type_total == '$' else (
                            amount / sale_rate if sale_rate > 0 else 0.0)
                        quantity += 1

                # c.quantity ya está fijado en $ (independiente de la moneda del
                # método) desde que se creó el abono; c.quantitybs es solo su
                # equivalente en Bs para mostrar en esta misma moneda.
                payments_amount_usd = 0.0
                for c in credits:
                    if c.method_pay_id == idMethodPay:
                        quantity += 1
                        if type_total == '$':
                            payments_amount += float(c.quantity)
                        elif type_total == 'Bs':
                            payments_amount += float(c.quantitybs)
                        payments_amount_usd += float(c.quantity)

                movements = CashMovement.objects.filter(
                    sale_scope,
                    date_time__date__gte=start,
                    date_time__date__lte=end,
                    method_pay_id=idMethodPay,
                    status=1,
                )
                cash_in_usd = 0.0
                cash_out_usd = 0.0
                for mov in movements:
                    quantity += 1
                    amount_dl = float(mov.amount_dl)  # ya es el equivalente histórico correcto
                    if mov.tipo == 'INGRESO':
                        cash_in += amount_dl if type_total == '$' else float(mov.amount_bs)
                        cash_in_usd += amount_dl
                    elif mov.tipo == 'EGRESO':
                        cash_out += amount_dl if type_total == '$' else float(mov.amount_bs)
                        cash_out_usd += amount_dl

                net_final = round((sales_amount + payments_amount + cash_in) - cash_out, 2)
                net_final_usd = round((sales_amount_usd + payments_amount_usd + cash_in_usd) - cash_out_usd, 2)
                grand_total_usd += net_final_usd

                data.append({
                    'id': idMethodPay,
                    'method': name,
                    'currency': type_total,
                    'quantity': quantity,
                    'sales_amount': round(sales_amount, 2),
                    'payments_amount': round(payments_amount, 2),
                    'cash_in': round(cash_in, 2),
                    'cash_out': round(cash_out, 2),
                    'net_final': net_final,
                })

        except Exception:
            logger.exception('Error generando payment methods report')

        return data, round(grand_total_usd, 2)

    def getByTypeSales(self, start, end, sale_scope, credit_scope, cashea_scope):
        """Igual razonamiento que getByPayMethod: cada venta en Bs se convierte
        a $ con SU PROPIA tasa (Sale.rate), no con la tasa de hoy.

        La porción de una venta al contado pagada con Cashea NO se cuenta en
        'Contado' (acumulado_usd): es una cuenta por cobrar, igual que una
        venta a crédito, así que se reporta aparte (totalCasheaFinanced).
        Cuando Cashea liquida un lote (ConciliacionCashea), ese ingreso SÍ es
        caja real, así que se suma a totalPayments igual que un abono de
        crédito (misma fila 'Abonos de créditos' del reporte).
        """
        data = {}
        cash = credit = payments = 0
        acumulado_usd = totalCredit = totalPayments = totalCashea = 0.0

        try:
            allPayments = (DetCredit.objects
                           .filter(credit_scope, last_credit_date__gte=start, last_credit_date__lte=end)
                           .exclude(operation='+').exclude(status=0).exclude(status=2))
            allSales = Sale.objects.filter(sale_scope, datejoined__gte=start, datejoined__lte=end).exclude(status=2)

            for a in allSales:
                if a.type_sale == 'Al Contado':
                    cash += 1
                    sale_rate = float(a.rate) if a.rate else 0.0
                    for received, method in (
                        (a.received, a.method_pay),
                        (a.received1, a.method_pay1),
                        (a.received2, a.method_pay2),
                    ):
                        if not method or received <= 0 or method.es_cashea:
                            continue
                        amount = float(received)
                        if str(method.type_symbol).strip() == 'Bs':
                            if sale_rate > 0:
                                acumulado_usd += amount / sale_rate
                        else:
                            acumulado_usd += amount

                elif a.type_sale == 'Crédito':
                    credit += 1
                    totalCredit += float(a.total)

            totalCashea = float(
                CuentaPorCobrarCashea.objects.filter(venta__in=allSales)
                .exclude(estatus='anulado')
                .aggregate(total=Sum('monto_financiado'))['total'] or 0
            )

            for a in allPayments:
                payments += 1
                totalPayments += float(a.quantity)

            # Se atribuye por CUENTA (su propia sede), no por lote completo:
            # un lote de Cashea puede mezclar cuentas de varias sedes, y
            # ConciliacionCashea no tiene sede propia para filtrar por ella.
            cuentas_conciliadas = CuentaPorCobrarCashea.objects.filter(
                cashea_scope, estatus='conciliado',
                conciliacion__fecha_deposito__gte=start, conciliacion__fecha_deposito__lte=end,
            )
            payments += cuentas_conciliadas.count()
            totalPayments += float(
                cuentas_conciliadas.aggregate(total=Sum('monto_financiado'))['total'] or 0
            )

            data = {
                'cash': cash, 'credit': credit, 'payments': payments,
                'totalCash': round(acumulado_usd, 2),
                'totalCredit': round(totalCredit, 2),
                'totalCashea': round(totalCashea, 2),
                'totalPayments': round(totalPayments, 2),
            }
        except Exception:
            logger.exception('Error generando type sales report')

        return data

    def getDiscountSales(self, start, end, sale_scope):
        data = []
        try:
            sales = Sale.objects.filter(sale_scope, datejoined__gte=start, datejoined__lte=end, discount__gt=0).exclude(status=2)
            for s in sales:
                data.append({
                    'date': s.datejoined.strftime('%d/%m/%Y'),
                    'client': s.client.names + ' ' + s.client.ci,
                    'invoice': '#' + s.invoice_number,
                    'discount': float(s.discount),
                })
        except Exception:
            logger.exception('Error generando discount sales report')
        return data

    def getPayments(self, start, end, credit_scope, cashea_scope):
        """Abonos de crédito + liquidaciones de Cashea recibidas en el rango:
        para el negocio ambas son lo mismo (dinero que efectivamente entró
        por una deuda pendiente), así que aparecen juntas en este detalle."""
        data = []
        try:
            allPayment = (DetCredit.objects
                          .filter(credit_scope, last_credit_date__gte=start, last_credit_date__lte=end, operation='-')
                          .exclude(status=0).exclude(status=2)
                          .select_related('method_pay', 'credit__client'))
            for p in allPayment:
                quantity = 0
                quantityBs = 0
                typeSimbol = p.method_pay.type_symbol
                client = p.credit.client.names + ' ' + p.credit.client.identity + '' + p.credit.client.ci
                if typeSimbol == '$':
                    quantity += float(p.quantity)
                elif typeSimbol == 'Bs':
                    quantityBs += float(p.quantitybs)
                data.append({
                    'date': p.last_credit_date.strftime('%d/%m/%Y'),
                    'client': client,
                    'method': p.method_pay.name,
                    'quantity': quantity,
                    'quantityBs': quantityBs,
                })

            # Una fila por CUENTA (su propio monto_financiado, en $), no por
            # lote: un lote puede mezclar sedes y ConciliacionCashea no tiene
            # sede propia para filtrar por ella.
            cuentas_conciliadas = (CuentaPorCobrarCashea.objects
                                   .filter(cashea_scope, estatus='conciliado',
                                           conciliacion__fecha_deposito__gte=start,
                                           conciliacion__fecha_deposito__lte=end)
                                   .select_related('venta', 'conciliacion__metodo_pago'))
            for c in cuentas_conciliadas:
                data.append({
                    'date': c.conciliacion.fecha_deposito.strftime('%d/%m/%Y'),
                    'client': f'Cashea - Factura #{c.venta.invoice_number}',
                    'method': c.conciliacion.metodo_pago.name,
                    'quantity': float(c.monto_financiado),
                    'quantityBs': 0,
                })
        except Exception:
            logger.exception('Error generando payments report')
        return data

    def getCashMovements(self, start, end, sale_scope):
        """
        amount_dl ya es el equivalente en $ congelado con la tasa del día en
        que se registró el movimiento (ver _cash_movement): sumarlo directo
        es correcto para cualquier rango de fechas, sin volver a convertir
        nada con la tasa de hoy.
        """
        data = []
        try:
            allMovements = (CashMovement.objects
                             .filter(sale_scope, date_time__date__gte=start, date_time__date__lte=end, status=1)
                             .select_related('method_pay', 'user')
                             .order_by('-date_time'))

            total_ingresos_usd = 0.0
            total_egresos_usd = 0.0

            for m in allMovements:
                amount_bs = float(m.amount_bs)
                amount_dl = float(m.amount_dl)
                amount = amount_bs if m.method_pay.type_symbol == 'Bs' else amount_dl

                if m.tipo == 'INGRESO':
                    total_ingresos_usd += amount_dl
                else:
                    total_egresos_usd += amount_dl

                hora_local = timezone.localtime(m.date_time)
                data.append({
                    'date': hora_local.strftime('%d/%m/%Y %I:%M %p'),
                    'user': m.user.username,
                    'tipo': m.tipo,
                    'method': m.method_pay.name,
                    'description': m.description.capitalize(),
                    'amount': amount,
                    'symbol': m.method_pay.type_symbol,
                })

            return {
                'movements': data,
                'total_mov_caja': round(total_ingresos_usd - total_egresos_usd, 2),
            }

        except Exception:
            logger.exception('Error generando cash movements report')
            return {'movements': [], 'totals': {}}

    def getByProducts(self, start, end, detsale_scope):
        """
        Agrupa por código de producto. El costo no se guarda histórico en el
        detalle de venta (solo el precio de venta), así que la ganancia se
        aproxima con el costo ACTUAL de ProductSede en la sede de cada venta
        (misma aproximación que ya existía antes de separar Producto/Sede).
        """
        data = []
        try:
            det_list = list(DetSale.objects
                             .filter(detsale_scope, sale__datejoined__gte=start, sale__datejoined__lte=end)
                             .exclude(sale__status=2)
                             .select_related('prod__category', 'prod__type_product', 'sale__sede'))

            product_ids = {d.prod_id for d in det_list}
            sede_ids = {d.sale.sede_id for d in det_list}
            cost_by_key = {
                (ps.product_id, ps.sede_id): ps.cost
                for ps in ProductSede.objects.filter(product_id__in=product_ids, sede_id__in=sede_ids)
            }

            by_code = {}
            for det in det_list:
                p = det.prod
                entry = by_code.setdefault(p.code, {
                    'code': p.code,
                    'quantity': 0.0,
                    'prod': f'{p.product} {p.type_product.name}',
                    'price': float(det.price),
                    'cost': float(cost_by_key.get((det.prod_id, det.sale.sede_id), 0)),
                    'total': 0.0,
                    'gain': 0.0,
                })
                qty = float(det.quantity)
                cost = float(cost_by_key.get((det.prod_id, det.sale.sede_id), 0))
                entry['quantity'] += qty
                entry['total'] += float(det.total)
                entry['gain'] += (float(det.price) - cost) * qty

            for entry in by_code.values():
                entry['total_dl'] = entry['price'] * entry['quantity']
                data.append(entry)
        except Exception:
            logger.exception('Error generando by products report')
        return data

    def get(self, request, *args, **kwargs):
        try:
            payMethod = []
            typeSales = {}
            byProducts = []
            discountSales = []
            payments = []
            movements = {'movements': [], 'total_mov_caja': 0}
            grand_total = 0

            start = self.kwargs['start']
            end = self.kwargs['end']
            sale_scope, credit_scope, detsale_scope, cashea_scope = self._scope(request)

            # Los totales en $ de un rango de varios días NO usan "la tasa de
            # hoy": cada venta/movimiento ya tiene congelada la tasa del día
            # en que se registró (Sale.rate, CashMovement.amount_dl), y cada
            # método de abajo convierte con esa tasa histórica, no con una
            # global. Así el reporte de una semana da el monto exacto aunque
            # la tasa haya cambiado día a día.
            if self.kwargs['type'] == 1:
                template = get_template('sale/reportSales.html')
                payMethod, grand_total = self.getByPayMethod(start, end, sale_scope, credit_scope)
                typeSales = self.getByTypeSales(start, end, sale_scope, credit_scope, cashea_scope)
                discountSales = self.getDiscountSales(start, end, sale_scope)
                payments = self.getPayments(start, end, credit_scope, cashea_scope)
                movements = self.getCashMovements(start, end, sale_scope)
            elif self.kwargs['type'] == 2:
                template = get_template('sale/reportProducts.html')
                byProducts = self.getByProducts(start, end, detsale_scope)

            totals = 0
            totalsBs = 0
            for i in payMethod:
                totals += i.get('net_final', 0) if i.get('currency') == '$' else 0
                totalsBs += i.get('net_final', 0) if i.get('currency') == 'Bs' else 0

            totalDiscounts = sum(i['discount'] for i in discountSales)
            totalPayments = sum(i['quantity'] for i in payments)
            totalPaymentsBs = sum(i['quantityBs'] for i in payments)

            totalsByProducts = sum(i['total'] for i in byProducts)
            totalProducts = sum(i['gain'] for i in byProducts)
            totalPSales = sum(i['total_dl'] for i in byProducts)

            totalIncome = float(typeSales.get('totalCash', 0)) + float(typeSales.get('totalPayments', 0))
            totalTypeSales = (float(typeSales.get('totalCash', 0)) + float(typeSales.get('totalCredit', 0))
                               + float(typeSales.get('totalCashea', 0)) + float(typeSales.get('totalPayments', 0)))

            # El logo se referencia por ruta relativa (/media/...) y link_callback lo
            # resuelve en disco; una URL absoluta con el Host de la petición no la
            # reconoce safe_pdf_link_callback (y con ALLOWED_HOSTS=['*'] sería SSRF).
            logo_uri = settings.MEDIA_URL + 'img/logo/logo.png'
            logo_ok = os.path.isfile(os.path.join(settings.MEDIA_ROOT, 'img/logo/logo.png'))
            context = {
                'day': f'{start} - {end}',
                'detTypeSales': typeSales,
                'payMethod': payMethod,
                'grand_total_usd': grand_total,
                'totalTypeSales': totalTypeSales,
                'totalIncome': totalIncome,
                'discountSales': discountSales,
                'totalDiscounts': totalDiscounts,
                'totalPayments': totalPayments,
                'totalPaymentsBs': totalPaymentsBs,
                'payments': payments,
                'movements': movements,
                'totals': round(totals, 2),
                'totalsBs': round(totalsBs, 2),
                'byProducts': byProducts,
                'totalsByProducts': totalsByProducts,
                'totalProducts': totalProducts,
                'totalPSales': totalPSales,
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
            logger.exception('Error generando el PDF de reportes de venta')
        return HttpResponseRedirect(reverse_lazy('crud:sale_list'))
