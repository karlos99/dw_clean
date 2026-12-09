# Generated manually for Support Admin page settings

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('desi', '0037_alter_supportdefaultrulecriteria_result_operator'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SupportAdminPageSettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('show_school_access', models.BooleanField(default=True, help_text='Show the School Access tab on Support Admin.')),
                ('show_assigned_assessments', models.BooleanField(default=True, help_text='Show the Assigned Assessments tab on Support Admin.')),
                ('show_entered_supports', models.BooleanField(default=True, help_text='Show the Entered Supports tab on Support Admin.')),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='desi_support_admin_page_updated', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Support Admin Page Settings',
                'verbose_name_plural': 'Support Admin Page Settings',
            },
        ),
    ]