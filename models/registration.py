from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, Numeric
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import uuid
from db.extensions import db

class Registration(db.Model):
    __tablename__ = 'registrations'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = Column(UUID(as_uuid=True), ForeignKey('events.id', ondelete='CASCADE'), nullable=False, index=True)
    team_id = Column(UUID(as_uuid=True), ForeignKey('teams.id', ondelete='CASCADE'), nullable=False, index=True)
    contact_name = Column(String(120))
    contact_phone = Column(String(32))
    contact_email = Column(String(120))
    waiver_signed = Column(Boolean, default=False, nullable=False)
    payment_status = Column(String(24), default='pending', nullable=False)
    status = Column(String(24), default='pending', nullable=False)
    checked_in_at = Column(DateTime(timezone=True))
    seed_number = Column(Integer)
    notes = Column(Text)
    source = Column(String(16), default='online', server_default='online', nullable=False)  # online | walk_in
    points = Column(Numeric(10, 2))  # points_table format
    payment_reference = Column(String(80))
    canceled_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    event = relationship('Event', back_populates='registrations')
