# The FAQ model was removed from code (the FAQ page is a static template and
# nothing reads this table). Remove it from Django's state only: the
# content_faq table and any rows in it are kept, so no data is lost on
# deploy. To drop it later, once confirmed unused, run in a new migration:
#   migrations.RunSQL('DROP TABLE IF EXISTS content_faq;')
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('content', '0013_seed_addon_service_charges'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.DeleteModel(name='FAQ')],
            database_operations=[],
        ),
    ]
