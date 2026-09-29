from django.shortcuts import render

# Create your views here.
from django.contrib.auth import *
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.http import JsonResponse
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView, ListView

from mf.user.forms import UserForm
from mf.crud.mixins import IsSuperuserMixin, ValidatePermissionMixin
from mf.crud.functions import *

from mf.user.models import User
# NUEVO: Sede para poblar el <select> del modal y para asignarla al usuario.
# Ajusta la ruta del import si tu app se llama distinto a 'crud'.
from mf.crud.models import Sede

# NUEVO: whitelist de perfiles válidos. Si mañana agregas un perfil nuevo,
# agrégalo aquí; cualquier valor de 'group' que llegue por POST y no esté
# en esta lista se rechaza. '1' es el único perfil con privilegios de
# superusuario.
GRUPOS_VALIDOS = ['1', '2', '3']
GRUPO_SUPERUSUARIO = '1'


class UserListView(LoginRequiredMixin, TemplateView):
    model = User
    template_name = 'user/list.html'
    permission_required = 'view_user', 'add_user', 'change_user', 'delete_user'

    @method_decorator(csrf_exempt)
    def dispatch(self, request, *args, **kwargs):
        # NOTA DE SEGURIDAD: csrf_exempt desactiva la protección CSRF de
        # Django para todo el POST de esta vista. Quedó así porque no está
        # confirmado si el JS del proyecto ya envía el token CSRF en cada
        # petición AJAX. Ver la explicación al final de la respuesta para
        # saber cómo verificarlo y quitar este exempt de forma segura.
        return super().dispatch(request, *args, **kwargs)

    def _usuario_en_sede_permitida(self, target_user):
        """
        NUEVO: True si el usuario logueado puede operar sobre target_user
        según las sedes. Un superusuario siempre puede. Un usuario normal
        solo puede operar sobre usuarios de su(s) propia(s) sede(s).
        """
        request_user = self.request.user
        if request_user.is_superuser:
            return True
        sedes_permitidas_ids = request_user.get_sedes_permitidas().values_list('id', flat=True)
        return target_user.sede_id in sedes_permitidas_ids

    def post(self, request, *args, **kwargs):
        data = {}
        try:
            action = request.POST['action']

            if action == 'searchdata':
                data = []
                queryset = User.objects.all().exclude(pk=1)

                # NUEVO: si el usuario logueado NO es superusuario, solo debe
                # ver los usuarios de su(s) propia(s) sede(s).
                if not request.user.is_superuser:
                    sedes_permitidas = request.user.get_sedes_permitidas()
                    queryset = queryset.filter(sede__in=sedes_permitidas)

                for i in queryset:
                    data.append(i.toJSON())

            elif action == 'add':
                perms = ['add_user']
                group = request.user.groups.first()
                authorized = ValidatePermissions(perms, group)
                if not authorized:
                    data['error'] = 'Disculpe, usted no tiene permisos para ejecutar esta acción'
                    return JsonResponse(data, safe=False)

                group_id = request.POST.get('group')

                # CORREGIDO (seguridad): antes se aceptaba cualquier valor de
                # 'group' y se confiaba ciegamente en si era '1' para volver
                # al usuario superusuario. Ahora: se valida contra una
                # whitelist, y solo un superusuario puede crear a otro
                # superusuario.
                if group_id not in GRUPOS_VALIDOS:
                    data['error'] = 'Perfil de usuario inválido'
                    return JsonResponse(data, safe=False)
                if group_id == GRUPO_SUPERUSUARIO and not request.user.is_superuser:
                    data['error'] = 'No tiene permisos para asignar el perfil de superusuario'
                    return JsonResponse(data, safe=False)

                u = User()
                u.first_name = request.POST['first_name']
                u.last_name = request.POST['last_name']
                u.username = request.POST['username']
                u.set_password(request.POST['password'])
                u.is_superuser = (group_id == GRUPO_SUPERUSUARIO)

                # CORREGIDO (seguridad): un usuario no-superusuario ya no
                # puede elegir a qué sede asigna al nuevo usuario (antes
                # venía directo del POST) — se fuerza a su propia sede,
                # para que no pueda crear usuarios en otra sucursal.
                if request.user.is_superuser:
                    sede_id = request.POST.get('sede')
                else:
                    sede_id = request.user.sede_id

                if sede_id:
                    u.sede_id = sede_id
                elif not u.is_superuser:
                    data['error'] = 'Debe seleccionar una sede para este usuario'
                    return JsonResponse(data, safe=False)

                u.save()
                u.groups.add(group_id)

            elif action == 'edit':
                target = User.objects.get(pk=request.POST['id'])

                # NUEVO: proteger al usuario admin principal (pk=1), que el
                # listado ya oculta pero que antes sí se podía editar/borrar
                # a través de este endpoint adivinando el id.
                if target.pk == 1:
                    data['error'] = 'No tiene permisos para modificar este usuario'
                    return JsonResponse(data, safe=False)

                # CORREGIDO (seguridad crítica): antes 'edit' no validaba
                # ningún permiso. Cualquier usuario autenticado podía editar
                # su propio registro (o el de cualquier otro) y, combinado
                # con el bug de abajo, autoasignarse el perfil superusuario.
                perms = ['change_user']
                group = request.user.groups.first()
                authorized = ValidatePermissions(perms, group)
                if not authorized:
                    data['error'] = 'Disculpe, usted no tiene permisos para ejecutar esta acción'
                    return JsonResponse(data, safe=False)

                # NUEVO: aislamiento por sede — no se puede editar un
                # usuario que pertenece a una sede distinta a la propia,
                # salvo que quien edita sea superusuario.
                if not self._usuario_en_sede_permitida(target):
                    data['error'] = 'No tiene permisos para modificar usuarios de otra sede'
                    return JsonResponse(data, safe=False)

                group_id = request.POST.get('group')
                if group_id not in GRUPOS_VALIDOS:
                    data['error'] = 'Perfil de usuario inválido'
                    return JsonResponse(data, safe=False)
                if group_id == GRUPO_SUPERUSUARIO and not request.user.is_superuser:
                    data['error'] = 'No tiene permisos para asignar el perfil de superusuario'
                    return JsonResponse(data, safe=False)

                target.first_name = request.POST['first_name']
                target.last_name = request.POST['last_name']
                target.username = request.POST['username']

                # CORREGIDO: antes se llamaba set_password() aunque el campo
                # llegara vacío, reseteando la contraseña en cada edición.
                # Ahora solo se cambia si el usuario escribió algo.
                nueva_password = request.POST.get('password')
                if nueva_password:
                    target.set_password(nueva_password)

                target.is_superuser = (group_id == GRUPO_SUPERUSUARIO)

                # Igual que en 'add': un no-superusuario no puede mover al
                # usuario a otra sede.
                if request.user.is_superuser:
                    sede_id = request.POST.get('sede')
                else:
                    sede_id = request.user.sede_id

                if sede_id:
                    target.sede_id = sede_id
                elif not target.is_superuser:
                    data['error'] = 'Debe seleccionar una sede para este usuario'
                    return JsonResponse(data, safe=False)
                else:
                    target.sede_id = None

                target.save()
                target.groups.clear()
                target.groups.add(group_id)

            elif action == 'delete':
                target = User.objects.get(pk=request.POST['id'])

                # NUEVO: mismas protecciones que en 'edit'.
                if target.pk == 1:
                    data['error'] = 'No tiene permisos para eliminar este usuario'
                    return JsonResponse(data, safe=False)

                perms = ['delete_user']
                group = request.user.groups.first()
                authorized = ValidatePermissions(perms, group)
                if not authorized:
                    data['error'] = 'Disculpe, usted no tiene permisos para ejecutar esta acción'
                    return JsonResponse(data, safe=False)

                if not self._usuario_en_sede_permitida(target):
                    data['error'] = 'No tiene permisos para eliminar usuarios de otra sede'
                    return JsonResponse(data, safe=False)

                target.delete()
            else:
                data['error'] = 'Ha ocurrido un error'
        except Exception as e:
            # NOTA: se mantiene str(e) para no romper el flujo actual de tu
            # frontend (que muestra data.error tal cual), pero ten en cuenta
            # que esto puede exponer detalles internos (nombres de campos,
            # de tablas, etc.) a cualquier usuario autenticado. Si más
            # adelante quieres endurecerlo, lo ideal es loguear el error
            # completo en el servidor (logging.exception) y devolver al
            # cliente un mensaje genérico como 'Ha ocurrido un error
            # inesperado'.
            data['error'] = str(e)
        return JsonResponse(data, safe=False)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Mi usuario'
        context['list_url'] = reverse_lazy('user:users_list')
        context['form'] = UserForm()
        context['today'] = date.today()
        context['data'] = getCompanyData()
        context['today'] = date.today()
        context['events'] = get_events_today()
        context['q_events'] = get_q_events_today()
        # NUEVO: para poblar el <select name="sede"> del modal.
        # Si el usuario logueado no es superusuario, solo le mostramos su
        # propia sede (no tiene sentido ofrecerle otras si de todas formas
        # el backend la va a ignorar y forzar la suya).
        if self.request.user.is_superuser:
            context['sedes'] = Sede.objects.filter(status=1)
        else:
            context['sedes'] = Sede.objects.filter(pk=self.request.user.sede_id, status=1)
        return context
