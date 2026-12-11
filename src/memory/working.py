from prompts import COMPACTOR_PROMPT
from logger import logger

class WorkingMemory:
    def __init__(self, max_messages: int=20, model=None):
        '''Initializes working memory manager'''

        self.history = []
        self.current_task = []
        self.max_messages=max_messages
        self.model = model

    def add_to_history(self, message):
        '''Adds message to history, adding proper metadata. add_to_history 
        assumes that message is uncompacted, and is not a task chain'''

        self.history.append({
            "message": message,
            "compacted": False,
            "task": False
        })

        self.history = self.history[-self.max_messages:]
    
    def add_to_current_task(self, message):
        self.current_task.append(message)

    def add_task_to_history(self):
        '''Adds current task to history with proper metadata. Assumes that the task has not been compacted'''
        self.history.append({
            "message": self.current_task,
            "compacted": False,
            "task": True
        })

        self.current_task = []

    def get_context(self):
        """Unpacks history, strips metadata"""

        out = []

        for item in self.history:
            if item["task"]:
                for message in item['message']:
                    out.append(message)
            else:
                out.append(item['message'])

        return out

    def clear_history(self):
        self.history.clear()

    async def compact(self):
        """
        Compacts all uncompacted TASKS. Each task chain is replaced by its first
        user message plus an assistant message holding the summary.
        """

        for i in range(len(self.history)):
            item = self.history[i]

            if item["task"] and (not item["compacted"]):

                user_prompt = f"History:\n {self.history[:i]}. Task chain to be compacted: {item}"

                logger.debug("CONTEXT COMPACTION user_prompt: %s", user_prompt)

                conversation = [
                    {"role": "system", "content": COMPACTOR_PROMPT},
                    {"role": "user", "content": user_prompt}
                ]

                response = await self.model.generate(messages=conversation)
                summary, _, _ = self.model.parse_message(response)

                item["message"] = [
                    item["message"][0],
                    {"role": "assistant", "content": summary},
                ]
                item["compacted"] = True
