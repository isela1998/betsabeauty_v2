from django.contrib.auth.models import AbstractUser
from config.settings import MEDIA_URL, STATIC_URL
from django.db import models
from django.forms import model_to_dict

class User(AbstractUser):
    image = models.ImageField(upload_to='Users/', null=True, blank=True)

    sede = models.ForeignKey(
        'crud.Sede',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='usuarios',
        verbose_name='Sede'
    )
    sedes = models.ManyToManyField(
        'crud.Sede',
        blank=True,
        related_name='usuarios_con_acceso',
        verbose_name='Sedes con acceso adicional'
    )

    def get_image(self):
        if self.image:
            return '{}{}'.format(MEDIA_URL, self.image)
        return '{}{}'.format(STATIC_URL, 'img/empty.png')

    def get_sedes_permitidas(self):
        from django.db.models import Q
        Sede = self.sede.__class__ if self.sede else self.sedes.model
        ids = set(self.sedes.values_list('id', flat=True))
        if self.sede_id:
            ids.add(self.sede_id)
        return Sede.objects.filter(id__in=ids)

    def toJSON(self):
        item = model_to_dict(self, exclude=['password', 'user_permissions', 'last_login', 'sede', 'sedes'])
        if self.last_login:
            item['last_login'] = self.last_login.strftime('%Y-%m-%d')
        item['date_joined'] = self.date_joined.strftime('%Y-%m-%d')
        item['groups'] = [{'id': g.id, 'name': g.name} for g in self.groups.all()]
        item['full_name'] = self.get_full_name()
        item['image'] = self.get_image()
        item['sede'] = self.sede.toJSON() if self.sede else None
        item['sedes'] = [s.toJSON() for s in self.sedes.all()]
        return item
