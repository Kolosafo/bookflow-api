from django.db import migrations, models


def canonicalize_video_reminders(apps, schema_editor):
    VideoNotes = apps.get_model("books", "VideoNotes")
    Notes = apps.get_model("books", "Notes")
    NoteNotification = apps.get_model("notifications", "NoteNotification")
    alias = schema_editor.connection.alias
    # This runs while video_id is still globally unique, before many-note video
    # support is enabled. Existing canonical note IDs are left unchanged.
    for note in VideoNotes.objects.using(alias).all().iterator():
        if not note.video_id or str(note.video_id) == str(note.pk):
            continue
        if Notes.objects.using(alias).filter(pk=note.video_id, user_id=note.user_id).exists():
            continue
        NoteNotification.objects.using(alias).filter(user_id=note.user_id, noteId=note.video_id).update(noteId=str(note.pk))


class Migration(migrations.Migration):
    dependencies = [
        ("books", "0015_alter_videonotes_video_id"),
        ("notifications", "0003_alter_notenotification_reminder_time"),
    ]
    operations = [
        migrations.RunPython(canonicalize_video_reminders, migrations.RunPython.noop),
        migrations.AlterField(model_name="userextractedbooks", name="book_id", field=models.CharField(max_length=255)),
        migrations.AddConstraint(model_name="userextractedbooks", constraint=models.UniqueConstraint(fields=("user", "book_id"), name="unique_user_extracted_book")),
        migrations.AlterField(model_name="bookmarkbook", name="book_id", field=models.CharField(max_length=255)),
        migrations.AddConstraint(model_name="bookmarkbook", constraint=models.UniqueConstraint(fields=("user", "book_id"), name="unique_user_bookmark")),
        migrations.AlterField(model_name="videonotes", name="video_id", field=models.CharField(max_length=255)),
    ]
