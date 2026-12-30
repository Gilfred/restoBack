from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
import uuid
from typing import List, Optional
from joserfc import jwt
from joserfc.jwk import OctKey
from joserfc.errors import JoseError
from sqlalchemy.orm import Session
from app.database import get_session
from app.core.config import settings
from app.core.security import ALGORITHM
from app.services import auth_service
from app.models.user import User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)

def get_current_user(
    request: Request,
    db: Session = Depends(get_session),
    token: str = Depends(oauth2_scheme)
) -> User:
    # Try to get token from header (via oauth2_scheme) or cookie
    if not token:
        token = request.cookies.get("session_token")

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        key = OctKey.import_key(settings.SECRET_KEY)
        token_obj = jwt.decode(token, key, algorithms=[ALGORITHM])
        claims = token_obj.claims
        user_id_str: str = claims.get("sub")
        if user_id_str is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user_id = uuid.UUID(user_id_str)
    except (JoseError, ValueError):
        # Fallback to session token check for backward compatibility (if needed)
        # Or just raise unauthorized
        session = auth_service.get_session_by_token(db, token)
        if session:
            return session.user

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = auth_service.get_user_by_id(db, user_id=user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Retrieve session from DB: preferentially using claims["sid"], otherwise latest active session
    sid_str = claims.get("sid")
    active_session = None
    if sid_str:
        try:
            active_session = auth_service.get_session_by_id(db, uuid.UUID(sid_str))
        except (ValueError, TypeError):
            active_session = None

    if not active_session:
        # Fallback for backward compatibility (tokens without 'sid' or old format)
        active_session = db.query(auth_service.UserSession).filter(
            auth_service.UserSession.userId == user.id,
            auth_service.UserSession.isRevoked == False
        ).order_by(auth_service.UserSession.createdAt.desc()).first()

    if not active_session or active_session.isRevoked:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expirée ou déconnectée",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check if user matches session owner
    if active_session.userId != user.id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session invalide",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check session expiration (absolute or inactivity timeout)
    if auth_service.is_session_expired(active_session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expirée pour inactivité",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Update activity for legitimate user requests:
    # Filter out technical endpoints such as token refresh, polling or maintenance requests
    path = request.url.path if request else ""
    is_technical_endpoint = path.startswith("/auth/refresh") or request.headers.get("X-Technical-Request") == "true"

    if not is_technical_endpoint:
        auth_service.update_session_activity(db, active_session)

    # Attach the active session to request state for access in endpoints if needed
    request.state.current_session = active_session

    return user

def get_optional_current_user(
    request: Request,
    db: Session = Depends(get_session),
    token: Optional[str] = Depends(oauth2_scheme)
) -> Optional[User]:
    """Retrieve current user if authenticated, or return None if unauthenticated."""
    if not token and not request.cookies.get("session_token"):
        return None
    try:
        return get_current_user(request, db, token)
    except HTTPException:
        return None

def get_optional_user_restaurant_id(
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_session)
) -> Optional[uuid.UUID]:
    """Retrieve restaurant ID if user is authenticated and associated with a restaurant, else None."""
    if not current_user:
        return None
    try:
        return get_user_restaurant_id(current_user, db)
    except HTTPException:
        return None

def require_superadmin(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> User:
    # Robust check: ensure roles are loaded, even if relationship was lazy
    if not any(role.name.upper() == "SUPERADMIN" for role in current_user.roles if role.name):
        # Fallback: check database directly to be absolutely sure
        from app.models.associations import UserRole
        from app.models.role import Role

        is_superadmin = db.query(Role).join(UserRole).filter(
            UserRole.userId == current_user.id,
            Role.name == "SUPERADMIN"
        ).first() is not None

        if not is_superadmin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Seul le superAdmin peut effectuer cette action"
            )
    return current_user

def require_admin(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> User:
    """Check if the user is a restaurant ADMIN or a SUPERADMIN."""
    is_admin = any(role.name.upper() in ["ADMIN", "SUPERADMIN"] for role in current_user.roles if role.name)

    if not is_admin:
        # Fallback: check if they are an owner of any restaurant
        from app.models.restaurant import Restaurant
        is_owner = db.query(Restaurant).filter(Restaurant.ownerId == current_user.id).first() is not None
        if is_owner:
            is_admin = True

    if not is_admin:
        # Fallback 2: check database directly for roles
        from app.models.associations import UserRole
        from app.models.role import Role

        is_admin = db.query(Role).join(UserRole).filter(
            UserRole.userId == current_user.id,
            Role.name.in_(["ADMIN", "SUPERADMIN"])
        ).first() is not None

    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé: rôle ADMIN ou SUPERADMIN requis"
        )
    return current_user

def require_manager_cashier(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> User:
    """
    Check if the user is authorized to create orders (MANAGER_CASHIER, SUPERADMIN, owner).
    Explicitly forbids the ADMIN role.
    """
    from app.models.associations import UserRole
    from app.models.role import Role
    from app.models.restaurant import Restaurant
    from sqlalchemy import func

    # 1. Explicitly deny access if user has the ADMIN role
    is_admin = any(role.name and role.name.upper() == "ADMIN" for role in current_user.roles)
    if not is_admin:
        is_admin = db.query(Role).join(UserRole).filter(
            UserRole.userId == current_user.id,
            func.upper(Role.name) == "ADMIN"
        ).first() is not None

    if is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé: le rôle ADMIN n'est pas autorisé à créer une commande"
        )

    # 2. Check allowed roles for order creation (MANAGER_CASHIER, SUPERADMIN)
    allowed_roles = ["MANAGER_CASHIER", "SUPERADMIN"]
    is_manager = any(role.name and role.name.upper() in allowed_roles for role in current_user.roles)

    if not is_manager:
        # Fallback 1: check if they are an owner of any restaurant
        is_owner = db.query(Restaurant).filter(Restaurant.ownerId == current_user.id).first() is not None
        if is_owner:
            is_manager = True

    if not is_manager:
        # Fallback 2: check database directly for roles
        is_manager = db.query(Role).join(UserRole).filter(
            UserRole.userId == current_user.id,
            func.upper(Role.name).in_(allowed_roles)
        ).first() is not None

    if not is_manager:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé: seul un gérant ou administrateur peut accéder à cette fonction"
        )

    return current_user

def restrict_staff_modification(
    target_user_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> User:
    """
    Ensure that WAITER and MANAGER_CASHIER cannot modify their own roles/permissions
    or anyone else's. Only ADMIN or SUPERADMIN can perform these actions.
    """
    # SUPERADMIN can do anything
    if any(role.name.upper() == "SUPERADMIN" for role in current_user.roles if role.name):
        return current_user

    # ADMIN can modify staff in their restaurant, but not themselves or other ADMINs/SUPERADMINs
    is_admin = any(role.name.upper() == "ADMIN" for role in current_user.roles if role.name)
    if is_admin:
        # Check if target user belongs to the same restaurant
        target_user = db.query(User).filter(User.id == target_user_id).first()
        if not target_user:
            raise HTTPException(status_code=404, detail="Utilisateur cible non trouvé")

        # ADMIN cannot modify themselves or other ADMINs (only SUPERADMIN can manage other ADMINs)
        is_target_admin = any(role.name.upper() in ["ADMIN", "SUPERADMIN"] for role in target_user.roles if role.name)
        if is_target_admin:
             raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Un ADMIN ne peut pas modifier ses propres rôles/permissions ou ceux d'un autre ADMIN"
            )

        if target_user.restaurantId != current_user.restaurantId:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Vous ne pouvez gérer que le personnel de votre propre restaurant"
            )

        return current_user

    # If not ADMIN or SUPERADMIN, deny access
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Vous n'avez pas la permission de modifier les rôles ou permissions"
    )

def check_permissions(*required_permissions: str):
    def permission_checker(
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_session)
    ) -> User:
        # SUPERADMIN has all permissions
        if any(role.name.upper() == "SUPERADMIN" for role in current_user.roles if role.name):
            return current_user

        # OWNER fallback: Restaurant owners have all permissions for their restaurant
        from app.models.restaurant import Restaurant
        is_owner = db.query(Restaurant).filter(Restaurant.ownerId == current_user.id).first() is not None
        if is_owner:
            return current_user

        # Get all permissions for the user's roles
        user_permissions = set()
        for role in current_user.roles:
            for perm in role.permissions:
                user_permissions.add(perm.name)

        # Fallback: check database directly if needed (in case of lazy loading)
        if not all(p in user_permissions for p in required_permissions):
            from app.models.associations import RolePermission, UserRole
            from app.models.permission import Permission
            from app.models.role import Role

            db_permissions = db.query(Permission.name).join(RolePermission).join(Role).join(UserRole).filter(
                UserRole.userId == current_user.id
            ).all()
            user_permissions.update([p[0] for p in db_permissions])

        if not all(p in user_permissions for p in required_permissions):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission manquante: {', '.join(required_permissions)}"
            )
        return current_user
    return permission_checker

def get_user_restaurant_id(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> uuid.UUID:
    """Retrieve the restaurant ID associated with the current user (owner or active staff)."""
    from app.services import restaurant_user_service
    from app.enums import UserRestaurantStatus
    from app.models.restaurant_user import RestaurantUser

    ru = restaurant_user_service.get_my_restaurant(db, current_user.id)
    if not ru:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="L'utilisateur n'est associé à aucun restaurant"
        )

    if isinstance(ru, dict):
        # Case for owners (returned as dict by get_my_restaurant)
        if ru.get("status") != UserRestaurantStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Le restaurant n'est pas actif"
            )
        restaurant = ru.get("restaurant")
        if not restaurant:
            raise HTTPException(status_code=500, detail="Données du restaurant manquantes")
        return restaurant.id

    if isinstance(ru, RestaurantUser):
        # Case for staff (returned as RestaurantUser object)
        if ru.status != UserRestaurantStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Votre accès au restaurant n'est pas encore actif ou a été révoqué"
            )
        return ru.restaurantId

    raise HTTPException(status_code=500, detail="Type de données restaurant inattendu")


def is_manager_or_admin(db: Session, user: User) -> bool:
    """
    Vérifie si l'utilisateur est MANAGER_CASHIER, ADMIN, SUPERADMIN
    ou propriétaire d'un restaurant.
    """
    from app.models.associations import UserRole
    from app.models.role import Role
    from app.models.restaurant import Restaurant
    from app.models.restaurant_user import RestaurantUser
    from app.enums import UserRestaurantStatus
    from sqlalchemy import func

    allowed_roles = ["MANAGER_CASHIER", "ADMIN", "SUPERADMIN"]

    # 1. Vérification via les rôles chargés
    if any(role.name and role.name.upper() in allowed_roles for role in user.roles):
        return True

    # 2. Fallback : propriétaire d'un restaurant (ADMIN par défaut)
    is_owner = db.query(Restaurant).filter(Restaurant.ownerId == user.id).first() is not None
    if is_owner:
        return True

    # 3. Fallback : vérification directe via UserRole en base
    has_user_role = db.query(Role).join(UserRole).filter(
        UserRole.userId == user.id,
        func.upper(Role.name).in_(allowed_roles)
    ).first() is not None
    if has_user_role:
        return True

    # 4. Fallback : vérification via RestaurantUser actif
    has_restaurant_role = db.query(Role).join(
        RestaurantUser, RestaurantUser.roleId == Role.id
    ).filter(
        RestaurantUser.userId == user.id,
        RestaurantUser.status == UserRestaurantStatus.ACTIVE,
        func.upper(Role.name).in_(allowed_roles)
    ).first() is not None

    return has_restaurant_role


#Autorise uniquement les utilisateurs ayant le rôle MANAGER_CASHIER ou ADMIN dans leur restaurant 
def require_manager_or_admin(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_session)
) -> User:
    """
    Autorise uniquement les utilisateurs ayant le rôle
    MANAGER_CASHIER, ADMIN, SUPERADMIN ou étant propriétaire du restaurant.
    """
    if not is_manager_or_admin(db, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé : rôle MANAGER_CASHIER ou ADMIN requis"
        )

    return current_user
