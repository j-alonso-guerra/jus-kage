"""Núcleo de Kage.

Este paquete pertenece al usuario y no sabe nada de ninguna empresa: todo dato de
empresa llega por el perfil cargado (`core.profile`). Solo `core.agent` importa el
Agent SDK; el resto del código habla con el agente a través de `core.agent.run`.
"""

__version__ = "0.14.0"
