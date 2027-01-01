import servicex_codegen
from ewkit_code_generator.request_translator import EWKitTranslator


def create_app(test_config=None, provided_translator=None):
    return servicex_codegen.create_app(
        test_config,
        provided_translator=(
            provided_translator if provided_translator else EWKitTranslator()
        ),
    )
