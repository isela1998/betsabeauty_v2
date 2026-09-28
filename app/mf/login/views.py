from django.contrib.auth import logout
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect
from django.views.generic import RedirectView
import config.settings as setting
from mf.crud.functions import *

class LoginFormView(LoginView):
    template_name = 'login.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect(setting.LOGIN_REDIRECT_URL)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        user = form.get_user()

        if not user.is_superuser and not user.sede_id and not user.sedes.exists():
            logout(self.request)
            form.add_error(None, 'Su usuario no tiene ninguna sede asignada. Contacte al administrador.')
            return self.form_invalid(form)

        self.request.session['sede_id'] = self._resolver_sede_activa(user)
        return response

    @staticmethod
    def _resolver_sede_activa(user):
        if user.sede_id:
            return user.sede_id
        primera_sede = user.sedes.first()
        return primera_sede.id if primera_sede else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['data'] = getCompanyData()
        return context

class LogoutRedirectView(RedirectView):
    pattern_name = 'login'

    def dispatch(self, request, *args, **kwargs):
        logout(request)
        return super().dispatch(request, *args, **kwargs)