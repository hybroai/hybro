def test_container_startup_binds_file_storage_to_conversation_runtime():
    with open("container.py") as source_file:
        source = source_file.read()

    assert (
        "conversation_runtime.bind_attachment_metadata_reader(file_storage)" in source
    )
