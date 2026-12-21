from servicex_app.decorators import auth_required
from servicex_app.resources.servicex_resource import ServiceXResource
from servicex_app.transformer_manager import TransformerManager


class DeploymentStatus(ServiceXResource):
    @classmethod
    def make_api(cls, transformer_manager: TransformerManager):
        cls.transformer_manager = transformer_manager

    @auth_required
    def get(self, request_id):
        """
        Returns how many transformer pilots are running for a given request.
        :param request_id: UUID of transformation request.
        """
        return {"replicas": self.transformer_manager.get_worker_count(request_id)}
