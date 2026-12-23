import sys; sys.path.insert(0,'../w')
from res import *
F='gateway/session_recovery.py'
resolve(F,[
'''        from gateway.session_dm_threads import dm_thread_key_source, session_db_for_source, telegram_extra_for
        resolver = getattr(self, "source_resolver", None)
        if resolver is not None:
            resolver(source)
        keyed = key_source if key_source is not None else source
        group_per_user, thread_per_user = session_isolation_flags(self.config, keyed.platform)
''',
'''            dm_thread_key_source(keyed, telegram_extra_for(keyed, self.config), lambda: session_db_for_source(self, keyed)),
            group_sessions_per_user=group_per_user, thread_sessions_per_user=thread_per_user,
''',
'''            self._retire_replaced_goal_and_loop(session_key, end_session_id, end_reason)
        if self._persistence_for_key(session_key) and create_kwargs:
'''])
s=open(F).read()
s=s.replace('''        db = self._db_for_key(session_key)
        if db is None or not old_session_id:''','''        db = self._persistence_for_key(session_key)
        if db is None or not old_session_id:''')
s=s.replace('self._lazy("_rows_pending", set).discard','self._rows_pending.discard')
open(F,'w').write(s)
F='gateway/session_transcript.py'
resolve(F,[
'''            if unless_flag:
                return store.messages.has_platform_message_id(session_id, platform_message_id, unless_flag=unless_flag)
            return store.messages.has_platform_message_id(session_id, platform_message_id)
''',
lambda o,b,t:o.replace('db = self._db_for_session_id(session_id)\n            if db is None','store = self._persistence_for_session_id(session_id)\n            if store is None').replace('db.active_user','store.messages.active_user').replace('db.set_user','store.messages.set_user')+t,
't',
lambda o,b,t:o.replace('"turns_undone", "target_text"}``','"turns_undone", "target_text", "undo_since"}``').replace('db = self._db_for_session_id(session_id)\n        if not db:','store = self._persistence_for_session_id(session_id)\n        if not store:'),
't',
'''                outcome = store.messages.rewind_user_turn(
                    session_id, -max(n, 1), require_retryable=True, require_composite=True)
            except RewindTargetUnavailable as e:
'''])
sub(F,'            from hermes_state_rewind import RewindTargetUnavailableError\n','')
s=open(F).read()
i=s.index('        if not self._db_for_session_id(session_id):\n            return []'); j=s.index('        except Exception as e:\n            logger.error("Transcript row read failed')
s=s[:i]+'''        return self.load_transcript(session_id, repair_alternation=False)

'''+s[s.index('    def rewrite_transcript(\n',j):]
open(F,'w').write(s)
