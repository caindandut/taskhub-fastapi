from datetime import UTC, datetime, timedelta

from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.core.constants import (
    EMAIL_ALREADY_REGISTERED,
    INACTIVE_USER,
    INCORRECT_CURRENT_PASSWORD,
    INVALID_CREDENTIALS,
    INVALID_TOKEN,
)
from app.core.exceptions import (
    AuthenticationException,
    BadRequestException,
    ConflictException,
)
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
    hash_password,
    hash_token,
    verify_password,
    verify_password_dummy,
)
from app.models import RefreshToken, User
from app.models.enums import UserRole
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.schemas.auth import ChangePasswordRequest, LoginRequest, TokenResponse
from app.schemas.user import UserCreate, UserUpdate


class AuthService:
    def __init__(
        self,
        user_repository: UserRepository,
        token_repository: RefreshTokenRepository,
        settings: Settings,
    ) -> None:
        self.user_repository = user_repository
        self.token_repository = token_repository
        self.settings = settings

    async def register(self, payload: UserCreate) -> User:
        if await self.user_repository.get_by_email(payload.email) is not None:
            raise ConflictException(EMAIL_ALREADY_REGISTERED)
        hashed_pw = await run_in_threadpool(hash_password, payload.password)
        user = User(
            email=payload.email,
            full_name=payload.full_name,
            hashed_password=hashed_pw,
            role=UserRole.MEMBER,
            is_active=True,
        )
        return await self.user_repository.create(user)

    async def _issue_tokens(self, user_id: int) -> TokenResponse:
        secret = self.settings.jwt_secret_key.get_secret_value()
        algorithm = self.settings.jwt_algorithm
        access_token = create_access_token(
            subject=user_id,
            secret_key=secret,
            algorithm=algorithm,
            expires_delta=timedelta(minutes=self.settings.access_token_expire_minutes),
        )
        refresh_token = create_refresh_token(
            subject=user_id,
            secret_key=secret,
            algorithm=algorithm,
            expires_delta=timedelta(days=self.settings.refresh_token_expire_days),
        )
        token_hash = hash_token(refresh_token)
        expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(
            days=self.settings.refresh_token_expire_days
        )
        await self.token_repository.create(
            RefreshToken(
                user_id=user_id,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )
        return TokenResponse(access_token=access_token, refresh_token=refresh_token)

    async def login(self, payload: LoginRequest) -> TokenResponse:
        user = await self.user_repository.get_by_email(payload.email)
        if user is None:
            await run_in_threadpool(verify_password_dummy, payload.password)
            raise AuthenticationException(INVALID_CREDENTIALS)
        is_valid = await run_in_threadpool(
            verify_password, payload.password, user.hashed_password
        )
        if not is_valid:
            raise AuthenticationException(INVALID_CREDENTIALS)
        if not user.is_active:
            raise AuthenticationException(INACTIVE_USER)
        return await self._issue_tokens(user.id)

    async def refresh(self, refresh_token: str) -> TokenResponse:
        secret = self.settings.jwt_secret_key.get_secret_value()
        algorithm = self.settings.jwt_algorithm
        user_id = decode_refresh_token(
            token=refresh_token,
            secret_key=secret,
            algorithm=algorithm,
        )
        token_hash = hash_token(refresh_token)
        token_record = await self.token_repository.get_by_token_hash(token_hash)
        if token_record is None:
            raise AuthenticationException(INVALID_TOKEN)

        # Reuse detection: if token is already revoked, revoke all tokens for this user
        if token_record.revoked_at is not None:
            await self.token_repository.revoke_all_for_user(token_record.user_id)
            await self.token_repository.session.commit()
            raise AuthenticationException(INVALID_TOKEN)

        now = datetime.now(UTC).replace(tzinfo=None)
        if token_record.expires_at <= now:
            raise AuthenticationException(INVALID_TOKEN)

        user = await self.user_repository.get(user_id)
        if user is None:
            raise AuthenticationException(INVALID_TOKEN)
        if not user.is_active:
            raise AuthenticationException(INACTIVE_USER)

        # Atomic rotate: update WHERE revoked_at IS NULL, check rowcount
        revoked = await self.token_repository.revoke_active_by_hash(token_hash, now)
        if not revoked:
            # Race condition: another concurrent request already rotated this token
            await self.token_repository.revoke_all_for_user(user.id)
            await self.token_repository.session.commit()
            raise AuthenticationException(INVALID_TOKEN)

        return await self._issue_tokens(user.id)

    async def logout(self, refresh_token: str) -> None:
        secret = self.settings.jwt_secret_key.get_secret_value()
        algorithm = self.settings.jwt_algorithm
        decode_refresh_token(
            token=refresh_token,
            secret_key=secret,
            algorithm=algorithm,
        )
        token_hash = hash_token(refresh_token)
        now = datetime.now(UTC).replace(tzinfo=None)
        revoked = await self.token_repository.revoke_active_by_hash(token_hash, now)
        if not revoked:
            raise AuthenticationException(INVALID_TOKEN)

    async def get_current_user(self, token: str) -> User:
        user_id = decode_access_token(
            token=token,
            secret_key=self.settings.jwt_secret_key.get_secret_value(),
            algorithm=self.settings.jwt_algorithm,
        )
        user = await self.user_repository.get(user_id)
        if user is None:
            raise AuthenticationException(INVALID_TOKEN)
        if not user.is_active:
            raise AuthenticationException(INACTIVE_USER)
        return user

    async def update_profile(self, user: User, payload: UserUpdate) -> User:
        values = payload.model_dump(exclude_unset=True)
        if not values:
            return user
        return await self.user_repository.update(user, values)

    async def change_password(self, user: User, payload: ChangePasswordRequest) -> None:
        is_valid = await run_in_threadpool(
            verify_password, payload.current_password, user.hashed_password
        )
        if not is_valid:
            raise BadRequestException(INCORRECT_CURRENT_PASSWORD)
        new_hashed_password = await run_in_threadpool(
            hash_password, payload.new_password
        )
        await self.user_repository.update(
            user, {"hashed_password": new_hashed_password}
        )
        await self.token_repository.revoke_all_for_user(user.id)
