from typing import Annotated

from fastapi import Depends

from src.auth import Principal, require
from src.constants import WRITE_ROLES

Actor = Annotated[Principal, Depends(require())]
Writer = Annotated[Principal, Depends(require(*WRITE_ROLES))]
