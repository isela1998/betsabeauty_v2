# Generado a mano (no hay settings.py en este checkout para correr
# makemigrations: está en .gitignore por contener credenciales). Sigue el
# mismo estilo que las migraciones anteriores.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('crud', '0005_sede_por_documento'),
    ]

    operations = [
        migrations.AddField(
            model_name='dolar',
            name='sede',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                to='crud.sede', verbose_name='Sede (vacío = tasa global)',
            ),
        ),
        migrations.AddConstraint(
            model_name='dolar',
            constraint=models.UniqueConstraint(
                condition=models.Q(('sede__isnull', False)),
                fields=('sede',), name='unique_dolar_por_sede',
            ),
        ),
    ]
