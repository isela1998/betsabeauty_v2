from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.http import JsonResponse

from mf.crud.models import Sede


@login_required
@csrf_exempt
@require_POST
def switch_active_sede(request):
    data = {}
    try:
        sede_id = request.POST.get('sede')  # puede venir vacío ("Todas las sedes")

        if not sede_id:
            # Solo un superusuario puede quedarse sin una sede específica
            # (vista consolidada de todas las sedes a la vez).
            if not request.user.is_superuser:
                data['error'] = 'Debe seleccionar una sede'
                return JsonResponse(data, safe=False)
            request.session['sede_id'] = None
            return JsonResponse({'ok': True}, safe=False)

        sede = Sede.objects.filter(pk=sede_id, status=1).first()
        if not sede:
            data['error'] = 'Sede inválida'
            return JsonResponse(data, safe=False)

        # Un no-superusuario solo puede cambiarse a una sede que tenga
        # permitida (su sede principal, o alguna de las de acceso extra).
        if not request.user.is_superuser:
            sedes_permitidas_ids = request.user.get_sedes_permitidas().values_list('id', flat=True)
            if sede.id not in sedes_permitidas_ids:
                data['error'] = 'No tiene acceso a esa sede'
                return JsonResponse(data, safe=False)

        request.session['sede_id'] = sede.id
        return JsonResponse({'ok': True}, safe=False)
    except Exception as e:
        data['error'] = str(e)
        return JsonResponse(data, safe=False)
