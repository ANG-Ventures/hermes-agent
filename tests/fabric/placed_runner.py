"""What a turn on a pool computer asks of the gateway's runner beside the chat itself."""


class PlacedRunner:
    #: The pictures the turn's preparation kept for the model itself (``_enrich_inbound_images``).
    pictures = ()

    def _consume_pending_native_image_paths(self, _key):
        taken, self.pictures = list(self.pictures), ()
        return taken

    @staticmethod
    def _proxy_error_result(text):
        return {"final_response": text, "messages": [], "api_calls": 0, "tools": []}
