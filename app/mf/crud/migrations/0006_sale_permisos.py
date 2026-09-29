from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('crud', '0005_sede_por_documento'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='sale',
            options={
                'ordering': ['id'],
                'permissions': [('view_sale_reports', 'Puede ver reportes de ventas')],
                'verbose_name': 'Venta',
                'verbose_name_plural': 'Ventas',
            },
        ),
    ]
