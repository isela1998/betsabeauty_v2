from django.contrib import admin

from mf.crud.models import ConciliacionCashea, CuentaPorCobrarCashea


@admin.register(CuentaPorCobrarCashea)
class CuentaPorCobrarCasheaAdmin(admin.ModelAdmin):
    list_display = ('id', 'id_transaccion_cashea', 'venta', 'monto_financiado', 'fecha_venta', 'estatus', 'conciliacion')
    list_filter = ('estatus',)
    search_fields = ('id_transaccion_cashea', 'venta__invoice_number')
    date_hierarchy = 'fecha_venta'


@admin.register(ConciliacionCashea)
class ConciliacionCasheaAdmin(admin.ModelAdmin):
    list_display = ('id', 'fecha_deposito', 'monto_total_seleccionado', 'monto_recibido_usd',
                     'comision', 'metodo_pago', 'estatus', 'usuario')
    list_filter = ('estatus', 'moneda', 'metodo_pago')
    search_fields = ('referencia',)
    date_hierarchy = 'fecha_deposito'
